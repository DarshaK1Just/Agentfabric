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

ROOT = Path(__file__).resolve().parents[1]

# In the dependency-enabled workflow every optional dependency is REQUIRED: a missing one must fail loudly,
# never skip. Locally, missing extras skip so a contributor without Docker or OpenTelemetry can still run the rest.
REQUIRE_FULL = os.environ.get("AGENTFABRIC_REQUIRE_FULL") == "1"


def has_module(name):
    """True if ``name`` imports. (``find_spec`` on a dotted name imports its parent and can raise.)"""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def requires(check, reason):
    """Class decorator: skip (or, under AGENTFABRIC_REQUIRE_FULL, FAIL) when ``check()`` is false.

    ``check`` is evaluated lazily when the class is set up, never at import time.
    """
    def decorate(cls):
        original = cls.__dict__.get("setUpClass")

        @classmethod
        def setUpClass(klass):
            if not check():
                if REQUIRE_FULL:
                    raise AssertionError(f"required prerequisite missing: {reason}")
                raise unittest.SkipTest(reason)
            if original is not None:
                original.__func__(klass)
            else:
                super(cls, klass).setUpClass()
        cls.setUpClass = setUpClass
        return cls
    return decorate


HAVE_STUDIO = all(has_module(m) for m in ("fastapi", "uvicorn", "httpx", "pydantic"))
HAVE_OTEL = has_module("opentelemetry") and has_module("opentelemetry.sdk") and \
    has_module("opentelemetry.exporter.otlp.proto.http")
studio_required = requires(lambda: HAVE_STUDIO, "install requirements-studio.lock")
secrets_required = requires(lambda: has_module("cryptography"), "install requirements-secrets.lock")
langgraph_required = requires(lambda: has_module("langgraph") and has_module("langchain_core"), "install requirements-langgraph-test.lock")
otel_required = requires(lambda: HAVE_STUDIO and HAVE_OTEL, "install requirements-otel-test.lock")

if HAVE_STUDIO:
    from fastapi.testclient import TestClient
    from agentfabric.studio import pgdb
    from agentfabric.studio.api import create_app
    from agentfabric.studio.auth import create_key, create_workspace
    from agentfabric.studio.config import Settings
    from agentfabric.studio.db import connect, open_db

BASELINE = "baseline/unprotected-v1.0"
CANDIDATE = "candidate/governed-v1.2"
WEAK_CANDIDATE = "candidate/governed-v1.1"
SCENARIOS = ("refund", "unknown", "scope", "crash")


@studio_required
class StudioCase(unittest.TestCase):
    lease_seconds = 30.0
    max_attempts = 3
    runner = "disabled"
    runner_timeout = 20.0
    max_active_jobs = 500
    force_postgres = False
    rate_limits = ""
    quotas = ""
    secret_keys = ""
    shared_provider_credentials = False
    execution_secret = ""
    connector_allow_private = False

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data_dir = Path(tmp.name)
        self.database_url = self.make_database_url()
        self.artifact_store_url = self.make_artifact_store()
        self.settings = Settings(artifact_store=self.artifact_store_url, data_dir=self.data_dir, lease_seconds=self.lease_seconds, poll_interval=0.05,
                                 max_attempts=self.max_attempts, runner=self.runner,
                                 runner_timeout=self.runner_timeout, max_active_jobs=self.max_active_jobs,
                                 database_url=self.database_url, rate_limits=self.rate_limits, quotas=self.quotas, secret_keys=self.secret_keys,
                                 shared_provider_credentials=self.shared_provider_credentials, execution_secret=self.execution_secret,
                                 connector_allow_private=self.connector_allow_private)
        self.conn = open_db(self.settings)
        self.addCleanup(self.conn.close)
        self.workspace, self.op_key, self.viewer_key = self.make_workspace("demo")
        self.client = TestClient(create_app(self.settings, providers=self.build_providers()), raise_server_exceptions=False)
        self.addCleanup(self.client.close)
        self.workers = []
        self.addCleanup(self.stop_workers)

    def make_artifact_store(self):
        """Default: the data directory's own store. Multi-environment tests override this with a shared one."""
        return ""

    def make_database_url(self):
        """SQLite by default. With AGENTFABRIC_STUDIO_TEST_BACKEND=postgres (and AGENTFABRIC_TEST_DATABASE_URL), every
        test gets its own PostgreSQL schema, so the whole suite runs on PostgreSQL."""
        base = os.environ.get("AGENTFABRIC_TEST_DATABASE_URL", "")
        if not base or (os.environ.get("AGENTFABRIC_STUDIO_TEST_BACKEND", "sqlite") != "postgres" and not self.force_postgres):
            return ""
        import psycopg
        schema = "t_" + uuid.uuid4().hex[:16]
        with psycopg.connect(base, autocommit=True) as admin:
            admin.execute(f"CREATE SCHEMA {schema}")

        def drop():
            with psycopg.connect(base, autocommit=True) as admin:
                admin.execute(f"DROP SCHEMA {schema} CASCADE")
        self.addCleanup(drop)
        self.addCleanup(pgdb.close_pool, base + ("&" if "?" in base else "?") + "options=-csearch_path%3D" + schema)
        return base + ("&" if "?" in base else "?") + "options=-csearch_path%3D" + schema

    def build_providers(self):
        return None  # default: whatever the environment configures

    # --------------------------------------------------------------- setup helpers
    def make_workspace(self, name):
        ws = create_workspace(self.conn, name)
        _, op = create_key(self.conn, ws, "operator", "test-op")
        _, viewer = create_key(self.conn, ws, "viewer", "test-viewer")
        return ws, op, viewer

    def server_env(self):
        """Environment for a separately started API or CLI process: same data dir, same PostgreSQL schema if any."""
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        if self.database_url:
            env["AGENTFABRIC_DATABASE_URL"] = self.database_url
        if self.artifact_store_url:
            env["AGENTFABRIC_ARTIFACT_STORE"] = self.artifact_store_url
        return env

    def start_worker(self, data_dir=None, **env):
        proc_env = dict(os.environ, PYTHONPATH=str(ROOT), AGENTFABRIC_LEASE_SECONDS=str(self.lease_seconds),
                        AGENTFABRIC_POLL_INTERVAL="0.05", AGENTFABRIC_MAX_POLL_INTERVAL="0.2", AGENTFABRIC_MAX_ATTEMPTS=str(self.max_attempts), AGENTFABRIC_RUNNER=self.runner,
                        AGENTFABRIC_RUNNER_TIMEOUT=str(self.runner_timeout), **env)
        if self.database_url:
            proc_env["AGENTFABRIC_DATABASE_URL"] = self.database_url
        if self.artifact_store_url:
            proc_env["AGENTFABRIC_ARTIFACT_STORE"] = self.artifact_store_url
        proc = subprocess.Popen([sys.executable, "-m", "agentfabric.studio.worker", "--data-dir", str(data_dir or self.data_dir)],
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
        conn = connect(self.settings.control_db, settings=self.settings)
        self.addCleanup(conn.close)
        return conn
