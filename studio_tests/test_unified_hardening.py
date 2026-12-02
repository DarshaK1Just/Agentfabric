"""Release regressions: reproduce boundary defects before implementation changes."""

import json
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from studio_tests import test_review_corrections as reviewed
from studio_tests import test_incidents as incidents
from agentfabric.studio import artifacts, executions, jobs, repro
from agentfabric.studio.go_bridge import GoBridge, AuthorityRejected, BridgeUncertain
from agentfabric.studio.sandbox import SandboxUnavailable


class ArtifactDeadlineTests(reviewed.TwoExecutionCase):
    def setUp(self):
        super().setUp()
        self.admit(deadline=600)
        self.data, self.sha, self.size, self.manifest = self.make_bundle()
        self.iid = self.announce_for(
            self.claim1, "runner-A", self.sha, self.size, self.manifest
        ).json()["id"]

    def expire(self):
        self.conn.execute(
            "UPDATE jobs SET deadline_ts=1 WHERE id=?", (self.claim1["id"],)
        )

    def test_upload_started_after_deadline_stores_nothing(self):
        self.expire()
        r = self.upload_for(self.claim1, "runner-A", self.iid, self.data)
        self.assertEqual(
            (r.status_code, r.json().get("error", {}).get("code")),
            (409, "deadline_exceeded"),
        )
        self.assertFalse(
            artifacts.open_store(self.settings).exists(self.workspace, self.sha)
        )

    def test_expiry_during_stream_stores_nothing(self):
        def chunks():
            yield self.data[:100]
            self.expire()
            yield self.data[100:]

        q = f"job_id={self.claim1['id']}&worker_id=w1&lease_epoch={self.claim1['lease_epoch']}&incarnation=runner-A"
        r = self.client.put(
            f"/v1/artifacts/intents/{self.iid}/content?{q}",
            content=chunks(),
            headers={
                "Authorization": "Bearer " + self.op_key,
                "X-Execution-Token": self.token(),
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(self.data)),
            },
        )
        self.assertEqual(r.status_code, 409, r.text)
        self.assertFalse(
            artifacts.open_store(self.settings).exists(self.workspace, self.sha)
        )

    def test_expiry_inside_store_keeps_only_unregistered_bytes(self):
        original = executions.store_content

        def slow_store(*args):
            original(*args)
            self.expire()

        with patch.object(executions, "store_content", new=slow_store):
            response = self.upload_for(self.claim1, "runner-A", self.iid, self.data)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertTrue(
            artifacts.open_store(self.settings).exists(self.workspace, self.sha)
        )
        self.assertEqual(
            self.register_for(self.claim1, "runner-A", self.iid).status_code, 409
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM registered_artifacts").fetchone()[
                0
            ],
            0,
        )

    def test_lease_expires_inside_final_store_io_registers_nothing(self):
        import time
        from agentfabric.studio.db import epoch_sql

        self.upload_for(self.claim1, "runner-A", self.iid, self.data)
        self.conn.execute(
            f"UPDATE jobs SET lease_expires_ts={epoch_sql(self.conn)}+0.7 WHERE id=?",
            (self.claim1["id"],),
        )
        store_type = type(self.conn.files.store)
        exists = store_type.exists
        observed = []

        def slow_exists(store, *args):
            value = exists(store, *args)
            observed.append(True)
            time.sleep(1.0)
            return value

        with patch.object(store_type, "exists", new=slow_exists):
            response = self.register_for(self.claim1, "runner-A", self.iid)
        self.assertEqual(
            observed, [True], "must lose the lease during the final storage boundary"
        )
        self.assertEqual(
            (response.status_code, response.json().get("error", {}).get("code")),
            (409, "lease_lost"),
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM registered_artifacts").fetchone()[
                0
            ],
            0,
        )

    def test_expiry_during_registration_never_inserts(self):
        self.upload_for(self.claim1, "runner-A", self.iid, self.data)
        original = artifacts.unpack

        def expire_during_verify(*args):
            result = original(*args)
            self.expire()
            return result

        with patch.object(artifacts, "unpack", new=expire_during_verify):
            r = self.register_for(self.claim1, "runner-A", self.iid)
        self.assertEqual(
            (r.status_code, r.json().get("error", {}).get("code")),
            (409, "deadline_exceeded"),
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM registered_artifacts").fetchone()[
                0
            ],
            0,
        )
        self.assertTrue(
            artifacts.open_store(self.settings).exists(self.workspace, self.sha),
            "valid immutable bytes remain for reconciliation",
        )


class BackendSelectionTests(incidents.IncidentCase):
    def test_reassigned_go_job_cannot_dispatch_python_after_config_change(self):
        self.failed_run(
            "failure", "RuntimeError", "failed", tool="lookup", call_result={"ok": True}
        )
        incident = self.incidents()[0]
        harness = self.post(
            "/v1/harnesses", {"name": "boundary", "code": "def run(ctx):\n return {}\n"}
        ).json()
        case = self.post(
            f"/v1/incidents/{incident['id']}/repro-cases",
            {"name": "boundary", "harness_id": harness["id"]},
        ).json()
        job, _ = jobs.submit(
            self.conn, self.workspace, "reproduction", {"case_id": case["id"]}, "sticky"
        )
        first = jobs.claim(self.conn, "go-worker", 30)
        executions.admit(
            self.conn,
            self.workspace,
            job["id"],
            "go-worker",
            first["lease_epoch"],
            "go-original",
            600,
        )
        self.conn.execute("UPDATE jobs SET lease_expires_ts=0 WHERE id=?", (job["id"],))
        second = jobs.claim(self.conn, "python-worker", 30)
        calls = []

        class PythonTrap:
            def run(self, *args):
                calls.append(True)
                raise SandboxUnavailable("would dispatch Python")

        with patch("agentfabric.studio.repro.get_sandbox", return_value=PythonTrap()):
            repro.run_reproduction_job(
                self.conn,
                replace(self.settings, runner="docker"),
                second,
                {"case_id": case["id"]},
            )
        self.assertEqual(
            calls,
            [],
            "Python dispatch must be fenced by durable Go admission, across ownership/config changes",
        )
        row = self.conn.execute(
            "SELECT * FROM repro_runs WHERE job_id=?", (job["id"],)
        ).fetchone()
        self.assertEqual(row["error_code"], "execution_requires_reconciliation")


class RedirectTests(unittest.TestCase):
    def test_credentials_never_follow_cross_origin_redirects(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                seen = []

                class Sink(BaseHTTPRequestHandler):
                    def do_GET(self):
                        seen.append(dict(self.headers))
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(b"{}")

                    def log_message(self, *args):
                        pass

                sink = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
                target = f"http://127.0.0.1:{sink.server_port}/capture"

                class Source(BaseHTTPRequestHandler):
                    def do_GET(self):
                        self.send_response(status)
                        self.send_header("Location", target)
                        self.end_headers()

                    def log_message(self, *args):
                        pass

                source = ThreadingHTTPServer(("127.0.0.1", 0), Source)
                threads = []
                for server in (sink, source):
                    t = threading.Thread(target=server.serve_forever, daemon=True)
                    t.start()
                    threads.append(t)
                bridge = GoBridge(
                    f"http://127.0.0.1:{source.server_port}",
                    "scoped-operator",
                    "scoped-execution-token",
                    "workspace",
                    {"job_id": "j", "worker_id": "w", "lease_epoch": 1},
                    "/unused",
                    "a" * 64,
                    "sha256:" + "b" * 64,
                )
                try:
                    try:
                        bridge.call("GET", "/authority")
                    except (AuthorityRejected, BridgeUncertain):
                        pass
                    self.assertEqual(
                        seen,
                        [],
                        "credential-bearing authority calls must refuse redirects",
                    )
                finally:
                    for server in (sink, source):
                        server.shutdown()
                        server.server_close()
                    for t in threads:
                        t.join()


class ProvenanceTests(unittest.TestCase):
    def test_go_inspection_is_not_python_host_observation(self):
        payload = {
            "isolation": {"backend": "go-docker", "network": "none"},
            "attestation": {"attested": True},
        }
        row = {
            k: None
            for k in (
                "id",
                "case_id",
                "job_id",
                "harness_digest",
                "fixtures_digest",
                "image",
                "reproduced",
                "error_code",
                "created_at",
                "completed_at",
            )
        }
        row.update(
            status="complete",
            payload_json=json.dumps(payload),
            evidence_digest=repro.sha256_json(payload),
        )
        basis = repro.run_view(row)["evidence_basis"]
        self.assertFalse(
            basis["host_observed"]["attested"],
            "Python did not independently inspect the Docker host",
        )
        self.assertEqual(basis["runner_reported"]["source"], "go_supervisor")
        self.assertFalse(basis["verified_business_outcome"])


from studio_tests import probe_baseline as probes


class ProviderIdentityTests(probes.HighAssuranceThresholdProbe):
    def test_p3_high_assurance_when_require_object_authority_is_disabled(self):
        observed = []
        post = self.post

        def checked_post(*args, **kwargs):
            response = post(*args, **kwargs)
            self.assertLess(response.status_code, 400, response.text)
            return response

        self.post = checked_post
        with patch.object(
            probes, "probe", side_effect=lambda name, **fields: observed.append(fields)
        ):
            super().test_p3_high_assurance_when_require_object_authority_is_disabled()
        self.assertEqual(
            observed[-1]["require_object_authority=False"], "insufficient_evidence"
        )


from studio_tests import test_release as release_cases


class HistoricalApprovalTests(release_cases.ReleaseCase):
    def test_pre_correction_approval_requires_current_policy_recheck(self):
        from agentfabric.studio import release

        self.suite()
        self.version("legacy-check")
        for _ in range(3):
            self.run_agent("legacy-check")
        code, report, _ = self.gate("--candidate", "legacy-check")
        self.assertEqual(code, 0)
        report.pop("assurance_policy_revision", None)
        digest = release.sha256_json(
            {k: v for k, v in report.items() if k != "report_digest"}
        )
        report["report_digest"] = digest
        self.conn.execute(
            "UPDATE release_checks SET report_json=?,report_digest=? WHERE id=?",
            (json.dumps(report), digest, report["id"]),
        )
        view = self.get("/v1/release-checks/" + report["id"]).json()
        self.assertTrue(view["report_intact"], "historical integrity is preserved")
        self.assertFalse(
            view["valid_for_release"],
            "an approval under old bypassable policy is not current approval",
        )
        self.assertTrue(view["stale"])
