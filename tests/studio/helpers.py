"""Shared fixtures for Studio tests: real worker processes, real SQLite, real HTTP app."""

import importlib.util
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HAVE_STUDIO = all(importlib.util.find_spec(m) for m in ("fastapi", "uvicorn", "httpx", "pydantic"))

if HAVE_STUDIO:
    from fastapi.testclient import TestClient
    from agentfabric.studio.api import create_app
    from agentfabric.studio.auth import create_key, create_workspace
    from agentfabric.studio.config import Settings
    from agentfabric.studio.db import connect, open_db

BASELINE = "baseline/unprotected-v1.0"
CANDIDATE = "candidate/governed-v1.2"
WEAK_CANDIDATE = "candidate/governed-v1.1"
SCENARIOS = ("refund", "unknown", "scope", "crash")


@unittest.skipUnless(HAVE_STUDIO, "install the 'studio' extra to run Studio tests")
class StudioCase(unittest.TestCase):
    lease_seconds = 30.0
    max_attempts = 3
    runner = "disabled"
    runner_timeout = 20.0

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data_dir = Path(tmp.name)
        self.settings = Settings(data_dir=self.data_dir, lease_seconds=self.lease_seconds, poll_interval=0.05,
                                 max_attempts=self.max_attempts, runner=self.runner,
                                 runner_timeout=self.runner_timeout)
        self.conn = open_db(self.settings)
        self.addCleanup(self.conn.close)
        self.workspace, self.op_key, self.viewer_key = self.make_workspace("demo")
        self.client = TestClient(create_app(self.settings), raise_server_exceptions=False)
        self.addCleanup(self.client.close)
        self.workers = []
        self.addCleanup(self.stop_workers)

    # --------------------------------------------------------------- setup helpers
    def make_workspace(self, name):
        ws = create_workspace(self.conn, name)
        _, op = create_key(self.conn, ws, "operator", "test-op")
        _, viewer = create_key(self.conn, ws, "viewer", "test-viewer")
        return ws, op, viewer

    def start_worker(self, **env):
        proc_env = dict(os.environ, PYTHONPATH=str(ROOT), AGENTFABRIC_LEASE_SECONDS=str(self.lease_seconds),
                        AGENTFABRIC_POLL_INTERVAL="0.05", AGENTFABRIC_MAX_ATTEMPTS=str(self.max_attempts), AGENTFABRIC_RUNNER=self.runner,
                        AGENTFABRIC_RUNNER_TIMEOUT=str(self.runner_timeout), **env)
        proc = subprocess.Popen([sys.executable, "-m", "agentfabric.studio.worker", "--data-dir", str(self.data_dir)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=proc_env, cwd=ROOT)
        self.workers.append(proc)
        return proc

    def stop_workers(self):
        for proc in self.workers:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

    # --------------------------------------------------------------- http helpers
    def hdr(self, key=None, idem=True):
        h = {"Authorization": f"Bearer {key or self.op_key}"}
        if idem:
            h["Idempotency-Key"] = uuid.uuid4().hex
        return h

    def get(self, path, key=None, **kw):
        return self.client.get(path, headers={"Authorization": f"Bearer {key or self.op_key}"}, **kw)

    def post(self, path, body=None, key=None, idem=None, **kw):
        headers = {"Authorization": f"Bearer {key or self.op_key}"}
        headers["Idempotency-Key"] = idem or uuid.uuid4().hex
        return self.client.post(path, json=body if body is not None else {}, headers=headers, **kw)

    def run_scenario(self, scenario, revision, role, timeout=60, **extra):
        r = self.post("/v1/jobs/scenario-runs", {"scenario_id": scenario, "revision": revision, "role": role, **extra})
        self.assertEqual(r.status_code, 202, r.text)
        job = self.wait_job(r.json()["id"], timeout)
        self.assertEqual(job["status"], "succeeded", job)
        return self.get(f"/v1/runs/{job['result']['run_id']}").json()

    def wait_job(self, job_id, timeout=60, terminal=("succeeded", "failed", "dead")):
        deadline = time.time() + timeout
        job = None
        while time.time() < deadline:
            job = self.get(f"/v1/jobs/{job_id}").json()
            if job["status"] in terminal:
                return job
            time.sleep(0.1)
        self.fail(f"job {job_id} did not finish: {job}")

    def evaluate(self, baseline=BASELINE, candidate=CANDIDATE, timeout=120):
        r = self.post("/v1/jobs/evaluations", {"baseline_revision": baseline, "candidate_revision": candidate})
        self.assertEqual(r.status_code, 202, r.text)
        job = self.wait_job(r.json()["id"], timeout)
        self.assertEqual(job["status"], "succeeded", job)
        return job["result"]["evaluation_id"]

    def add_all_cases(self):
        for sid in SCENARIOS:
            self.assertEqual(self.post("/v1/regression-cases", {"scenario_id": sid}).status_code, 201)

    def db(self):
        return connect(self.settings.control_db)
