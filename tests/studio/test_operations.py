"""Operational behaviour: readiness, production guard rails, first-run diagnostics, restart persistence."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from .helpers import BASELINE, CANDIDATE, HAVE_STUDIO, ROOT, StudioCase

if HAVE_STUDIO:
    from fastapi.testclient import TestClient
    from agentfabric.studio.api import create_app
    from agentfabric.studio.config import Settings, load_settings, production_problems


def cli(*args, env=None):
    return subprocess.run([sys.executable, "-m", "agentfabric.studio", *args], cwd=ROOT, capture_output=True,
                          text=True, env=dict(os.environ, PYTHONPATH=str(ROOT), **(env or {})))


class ReadinessTests(StudioCase):
    def test_health_is_liveness_and_reports_build(self):
        body = self.client.get("/v1/health").json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["environment"], "development")
        self.assertIn("build", body)

    def test_ready_is_degraded_without_a_worker_and_ready_with_one(self):
        first = self.client.get("/v1/ready")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["status"], "degraded")
        states = {c["id"]: c["state"] for c in first.json()["checks"]}
        self.assertEqual(states, {"database": "pass", "storage": "pass", "worker": "warn"})
        self.start_worker()
        import time
        for _ in range(100):
            if self.client.get("/v1/ready").json()["status"] == "ready":
                break
            time.sleep(0.1)
        self.assertEqual(self.client.get("/v1/ready").json()["status"], "ready")

    def test_ready_fails_closed_when_the_database_schema_is_wrong(self):
        self.conn.execute("PRAGMA user_version=0")
        response = self.client.get("/v1/ready")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "unavailable")
        self.assertNotIn(str(self.data_dir), response.text)  # no paths leak to unauthenticated callers


@unittest.skipUnless(HAVE_STUDIO, "install the 'studio' extra to run Studio tests")
class ProductionGuardTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=ROOT))  # not under /tmp
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_defaults_are_rejected_in_production(self):
        settings = load_settings({"AGENTFABRIC_ENV": "production"})
        problems = " ".join(production_problems(settings))
        self.assertIn("AGENTFABRIC_DATA_DIR", problems)
        with self.assertRaises(RuntimeError):
            create_app(settings)

    def test_temporary_directories_and_large_bodies_are_rejected(self):
        settings = load_settings({"AGENTFABRIC_ENV": "production", "AGENTFABRIC_DATA_DIR": "/tmp/af",
                                  "AGENTFABRIC_MAX_BODY_BYTES": "99999999"})
        problems = " ".join(production_problems(settings))
        self.assertIn("temporary", problems)
        self.assertIn("1 MiB", problems)

    def test_a_sane_production_configuration_starts_and_reports_itself(self):
        settings = load_settings({"AGENTFABRIC_ENV": "production", "AGENTFABRIC_DATA_DIR": str(self.dir),
                                  "AGENTFABRIC_BUILD_SHA": "abc123"})
        self.assertEqual(production_problems(settings), [])
        body = TestClient(create_app(settings)).get("/v1/health").json()
        self.assertEqual((body["environment"], body["build"]), ("production", "abc123"))

    def test_unknown_environments_are_refused(self):
        with self.assertRaises(ValueError):
            load_settings({"AGENTFABRIC_ENV": "staging-ish"})

    def test_worker_refuses_to_start_with_an_unsafe_production_configuration(self):
        result = cli("worker", env={"AGENTFABRIC_ENV": "production", "AGENTFABRIC_DATA_DIR": "/tmp/af-unsafe"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("Refusing to start in production", result.stderr)


@unittest.skipUnless(HAVE_STUDIO, "install the 'studio' extra to run Studio tests")
class DoctorTests(unittest.TestCase):
    def test_doctor_passes_on_a_fresh_install_and_warns_about_the_missing_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = cli("doctor", "--data-dir", tmp, "--json")
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(report["ok"])
        states = {c["id"]: c["state"] for c in report["checks"]}
        self.assertEqual(states["worker"], "warn")
        self.assertTrue(all(v in ("pass", "warn") for v in states.values()))

    def test_doctor_fails_with_an_actionable_message_for_unsafe_production_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = cli("doctor", "--data-dir", tmp, "--json", env={"AGENTFABRIC_ENV": "production"})
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(report["ok"])
        self.assertTrue(any(c["id"] == "production_config" and "temporary" in c["detail"] for c in report["checks"]))


class RestartTests(StudioCase):
    def test_state_survives_api_and_worker_restarts(self):
        """Acceptance (Phase A): V1 workflows keep working after the API and worker are restarted."""
        worker = self.start_worker()
        self.add_all_cases()
        first = self.run_scenario("refund", CANDIDATE, "candidate")
        evaluation_id = self.evaluate()
        before = self.get(f"/v1/releases/verdict?baseline={BASELINE}&candidate={CANDIDATE}").json()
        self.assertEqual(before["decision"], "eligible_for_human_review")

        worker.kill()  # hard stop, no graceful shutdown
        worker.wait()
        self.client.close()
        import dataclasses
        import time
        self.settings = dataclasses.replace(self.settings, worker_stale_seconds=1.0)
        self.client = TestClient(create_app(self.settings), raise_server_exceptions=False)  # a new API process

        run = self.get(f"/v1/runs/{first['id']}").json()
        self.assertTrue(run["trusted"])
        self.assertEqual(run["task_verification"], "verified")
        self.assertEqual(self.get(f"/v1/runs/{first['id']}/evidence").status_code, 200)
        after = self.get(f"/v1/releases/verdict?baseline={BASELINE}&candidate={CANDIDATE}").json()
        self.assertEqual(after["decision"], "eligible_for_human_review")
        self.assertEqual(after["evaluation_id"], before["evaluation_id"])
        self.assertEqual(len(self.get(f"/v1/evaluations/{evaluation_id}/report").json()["runs"]), 8)
        time.sleep(1.5)  # a dead worker stops counting as alive once its heartbeat is stale
        self.assertEqual(self.client.get("/v1/ready").json()["status"], "degraded")  # honest: no worker now

        self.start_worker()  # a fresh worker picks up new work against the same state
        again = self.run_scenario("crash", CANDIDATE, "candidate")
        self.assertEqual(again["task_verification"], "verified")
        self.assertEqual(len(self.get("/v1/runs").json()["items"]), 10)  # 1 + 8 evaluation runs + 1 after the restart


if __name__ == "__main__":
    unittest.main()
