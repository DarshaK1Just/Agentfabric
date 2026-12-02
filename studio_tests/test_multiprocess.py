"""Several REAL API and worker processes sharing one PostgreSQL database and one artifact store, with nothing else shared:
rate limits and tenant isolation are measured across processes, not assumed from single-process tests."""
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

import httpx

from .helpers import BASELINE, CANDIDATE, ROOT, has_module, requires
from .test_artifacts import SharedStoreCase

BASE_URL = os.environ.get("AGENTFABRIC_TEST_DATABASE_URL", "")
postgres_required = requires(lambda: bool(BASE_URL) and has_module("psycopg"),
                             "set AGENTFABRIC_TEST_DATABASE_URL and install requirements-postgres.lock")


class FleetCase(SharedStoreCase):
    rate_limits = ""

    def start_api(self, **env):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        data = tempfile.mkdtemp()  # each API process has its OWN data directory
        self.addCleanup(lambda: __import__("shutil").rmtree(data, ignore_errors=True))
        proc_env = dict(self.server_env(), AGENTFABRIC_RATE_LIMITS=self.rate_limits, **env)
        proc = subprocess.Popen([sys.executable, "-m", "agentfabric.studio", "serve", "--port", str(port), "--data-dir", data],
                                cwd=ROOT, env=proc_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (proc.terminate(), proc.wait(10)))
        url = f"http://127.0.0.1:{port}"
        for _ in range(150):
            try:
                if httpx.get(url + "/v1/health", timeout=1).status_code == 200:
                    return url
            except httpx.HTTPError:
                time.sleep(0.1)
        self.fail("API process did not start")

    def call(self, url, method, path, key, **kw):
        headers = {"Authorization": f"Bearer {key}", "Idempotency-Key": uuid.uuid4().hex}
        return httpx.request(method, url + path, headers=headers, timeout=20, **kw)


@postgres_required
class FleetRateLimitTests(FleetCase):
    rate_limits = "write=12,read=100000,workspace=100000,auth_fail=100000"

    def burst(self, urls, total=60):
        allowed = limited = 0
        for n in range(total):
            r = self.call(urls[n % len(urls)], "POST", "/v1/regression-cases", self.op_key, json={"scenario_id": "refund"})
            if r.status_code == 429:
                limited += 1
            else:
                allowed += 1
        return allowed, limited

    def test_a_shared_limit_holds_across_processes_and_a_per_process_limit_multiplies(self):
        shared = [self.start_api(AGENTFABRIC_RATE_LIMIT_MODE="shared") for _ in range(3)]
        allowed, limited = self.burst(shared)
        self.assertLessEqual(allowed, 14, f"a shared budget of 12/min admitted {allowed} requests across 3 processes")
        self.assertGreaterEqual(allowed, 12)
        self.assertEqual(allowed + limited, 60)
        self.dbx = self.db()
        self.dbx.execute("DELETE FROM rate_buckets")
        per_process = [self.start_api(AGENTFABRIC_RATE_LIMIT_MODE="process") for _ in range(3)]
        allowed_pp, _ = self.burst(per_process)
        self.assertGreater(allowed_pp, 24, f"documented behaviour: each process keeps its own budget ({allowed_pp} admitted)")


@postgres_required
class FleetIsolationTests(FleetCase):
    rate_limits = "auth_fail=100000,read=100000,write=100000,workspace=100000"

    def test_tenants_stay_separate_across_api_and_worker_processes_with_no_shared_local_files(self):
        other, other_op, _ = self.make_workspace("tenant-b")
        apis = [self.start_api(), self.start_api()]
        data_b = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(data_b, ignore_errors=True))
        self.start_worker()
        self.start_worker(data_dir=data_b)
        jobs = {self.op_key: [], other_op: []}
        for n in range(4):
            for key, revision, role in ((self.op_key, BASELINE, "baseline"), (other_op, CANDIDATE, "candidate")):
                r = self.call(apis[n % 2], "POST", "/v1/jobs/scenario-runs", key, json={
                    "scenario_id": ("scope", "unknown")[n % 2], "revision": revision, "role": role,
                    **({"reproduces_run_id": None})})
                self.assertEqual(r.status_code, 202, r.text)
                jobs[key].append(r.json()["id"])
        for key, ids in jobs.items():
            for job_id in ids:
                deadline = time.time() + 90
                while time.time() < deadline:
                    status = self.call(apis[0], "GET", f"/v1/jobs/{job_id}", key).json()["status"]
                    if status in ("succeeded", "failed", "dead"):
                        break
                    time.sleep(0.2)
                self.assertEqual(status, "succeeded", job_id)
        runs = {}
        for key in jobs:
            listing = self.call(apis[1], "GET", "/v1/runs?limit=100", key).json()["items"]
            runs[key] = {i["id"] for i in listing}
            self.assertEqual(len(runs[key]), 4, "each tenant sees exactly its own runs, whichever process answers")
        self.assertEqual(runs[self.op_key] & runs[other_op], set())
        for key, foreign in ((self.op_key, runs[other_op]), (other_op, runs[self.op_key])):
            for run_id in foreign:
                for api in apis:
                    self.assertEqual(self.call(api, "GET", f"/v1/runs/{run_id}", key).status_code, 404)
                    self.assertEqual(self.call(api, "GET", f"/v1/runs/{run_id}/events", key).status_code, 404)
        from agentfabric.studio.artifacts import open_store
        store = open_store(self.settings)
        self.assertEqual({ws for ws, _ in store.list()}, {self.workspace, other}, "sealed files are filed per tenant")
        sealed = self.db().execute("SELECT workspace_id, COUNT(*) FROM runs WHERE bundle_sha256 IS NOT NULL GROUP BY workspace_id").fetchall()
        self.assertEqual({r[0]: r[1] for r in sealed}, {self.workspace: 4, other: 4})


if __name__ == "__main__":
    unittest.main()
