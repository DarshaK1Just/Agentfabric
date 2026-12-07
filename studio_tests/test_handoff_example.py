"""The documented protocol example, executed for real against a separately started API process."""
import json
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path

import httpx

from .helpers import ROOT, studio_required
from .test_runner_protocol import SECRET, RunnerCase


@studio_required
class HandoffExampleTests(RunnerCase):
    def test_the_example_runner_completes_every_protocol_step_against_a_real_server(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = dict(self.server_env(), AGENTFABRIC_EXECUTION_SECRET=SECRET, AGENTFABRIC_LEDGERS="")
        server = subprocess.Popen([sys.executable, "-m", "agentfabric.studio", "serve", "--port", str(port), "--data-dir", str(self.data_dir)],
                                  cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (server.terminate(), server.wait(10)))
        url = f"http://127.0.0.1:{port}"
        for _ in range(150):
            try:
                if httpx.get(url + "/v1/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        authorization = self.authorize(job_id=self.claim1["id"])
        ledger = Path(self.data_dir) / "demo-provider.db"
        done = subprocess.run([sys.executable, "-m", "examples.runner_protocol_demo", "--url", url, "--operator-key", self.op_key,
                               "--execution-secret", SECRET, "--workspace", self.workspace, "--job", self.claim1["id"], "--worker", "w1",
                               "--epoch", "1", "--authorization", authorization, "--ledger", str(ledger)],
                              cwd=ROOT, env=dict(env, PYTHONPATH=str(ROOT)), capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        steps = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(steps["begin"], [200, "dispatch"])
        self.assertEqual(steps["artifact_register"], [200, True])
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM effects").fetchone()[0], 1, "provider-side evidence: one effect")
        self.assertEqual(len(self.get("/v1/artifacts").json()["items"]), 1)
        self.assertEqual(self.get("/v1/dispatch/intents?status=succeeded").json()["items"][0]["attempts"], 1)


if __name__ == "__main__":
    unittest.main()
