"""Existing customer assertions preserved; Go execution through actual worker/API."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import httpx
from studio_tests import test_customer_workflow as native_customer
from studio_tests.test_runner_protocol import SECRET
from agentfabric.studio import actions
from agentfabric.studio.api import create_app
from fastapi.testclient import TestClient
from dataclasses import replace


class GoCustomerWorkflowTests(native_customer.CustomerWorkflowTests):
    def setUp(self):
        super().setUp()
        if not os.environ.get("AF_GO_BINARY") or not os.environ.get("AF_SANDBOX_IMAGE"):
            self.skipTest("AF_GO_BINARY and AF_SANDBOX_IMAGE required")
        self.sock_dir = tempfile.TemporaryDirectory(prefix="af-go-customer-")
        self.addCleanup(self.sock_dir.cleanup)
        sock = str(Path(self.sock_dir.name) / "runner.sock")
        p = subprocess.Popen(
            [
                os.environ["AF_GO_BINARY"],
                "-initialize",
                "-state",
                self.sock_dir.name,
                "-socket",
                sock,
                "-workspace",
                self.workspace,
                "-enable-docker",
            ],
            env={
                k: v
                for k, v in os.environ.items()
                if k in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT")
            },
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(
            lambda: p.poll() is None and (p.terminate(), p.wait(timeout=27))
        )
        from agentfabric.studio._go.client import Runner

        for _ in range(100):
            try:
                health = Runner(sock).call("GET", "/v1/health")
                break
            except OSError:
                time.sleep(0.02)
        policy, _ = actions.register_policy(
            self.conn,
            self.workspace,
            "customer-harness",
            {
                "policy_version": 1,
                "rules": [
                    {
                        "id": "reproduce",
                        "tool": "execute_harness",
                        "environments": ["staging"],
                        "decision": "allow",
                    }
                ],
            },
        )
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        config = json.dumps(
            {
                self.workspace: {
                    "socket": sock,
                    "incarnation": health["instance_id"],
                    "image": os.environ["AF_SANDBOX_IMAGE"],
                    "control_url": f"http://127.0.0.1:{port}",
                    "operator_key": self.op_key,
                    "policy_id": policy["id"],
                    "deadline_seconds": 60,
                }
            }
        )
        self.go_env = {
            "AGENTFABRIC_GO_RUNNERS": config,
            "AGENTFABRIC_EXECUTION_SECRET": SECRET,
        }
        self.runner = "go"
        self.settings = replace(
            self.settings, runner="go", go_runners=config, execution_secret=SECRET
        )
        self.client.close()
        self.client = TestClient(
            create_app(self.settings, providers=self.build_providers()),
            raise_server_exceptions=False,
        )
        self.addCleanup(self.client.close)
        api = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "agentfabric.studio",
                "serve",
                "--port",
                str(port),
                "--data-dir",
                str(self.data_dir),
            ],
            env={
                **self.server_env(),
                **self.go_env,
                "AGENTFABRIC_RUNNER": "go",
                "AGENTFABRIC_LEDGERS": f"payments={self.ledger}@{self.workspace}",
                "AGENTFABRIC_SHARED_PROVIDER_CREDENTIALS": "1",
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(
            lambda: api.poll() is None and (api.terminate(), api.wait(timeout=10))
        )
        for _ in range(100):
            try:
                if httpx.get(f"http://127.0.0.1:{port}/v1/health").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.03)

        self.client.close()
        self.client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20)
        self.addCleanup(self.client.close)

    def start_worker(self, *args, **kwargs):
        return super().start_worker(*args, **{**self.go_env, **kwargs})

    def repro(self, case_id):
        result = super().repro(case_id)
        artifacts = self.get("/v1/artifacts?job_id=" + result["job_id"]).json()["items"]
        self.assertEqual(
            len(artifacts), 1, "Go evidence must be automatically registered"
        )
        self.assertTrue(artifacts[0]["integrity_verified"])
        self.assertFalse(artifacts[0]["business_outcome_verified"])
        return result
