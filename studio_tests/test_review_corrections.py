"""Source-level review corrections (each hypothesis was REPRODUCED against 369ef65 first; see docs/hypothesis-results.md):
shared-object deletion on rejection, cross-job completion, unbounded execution, runner-reported evidence presented as verified,
and provider account identity taken from configuration."""
import json
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from .helpers import has_module, secrets_required, studio_required
from .test_contracts import refund_contract
from .test_release import ReleaseCase
from .test_runner_protocol import RunnerCase, SECRET, art, ex, jobs, D

if has_module("fastapi"):
    from agentfabric.studio.auth import create_key
    from agentfabric.studio.config import Settings, production_problems, load_settings


class TwoExecutionCase(RunnerCase):
    """Two independent executions (jobs w1 and w2, own claims and incarnations) in one workspace."""

    def make_bundle(self, content=b"journal-bytes" * 40):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        src = Path(tmp) / "run"
        src.mkdir()
        (src / "journal.log").write_bytes(content)
        (src / "result.json").write_bytes(b'{"ok": true}')
        (Path(tmp) / "s").mkdir()
        path, sha, size, manifest = art.pack(src, Path(tmp) / "s")
        return Path(path).read_bytes(), sha, size, {"files": manifest["files"]}

    def second(self, worker="w2", incarnation="runner-2"):
        job, claim = self.new_job(worker)
        self.assertEqual(self.admit(claim=claim, incarnation=incarnation).status_code, 200)
        return claim, incarnation

    def announce_for(self, claim, incarnation, sha, size, manifest):
        return self.call("POST", "/v1/artifacts/intents", {**self.claim_body(claim), "incarnation": incarnation, "kind": "run_bundle", "sha256": sha,
                                                         "size": size, "manifest": manifest}, claim=claim)

    def upload_for(self, claim, incarnation, iid, data):
        q = f"job_id={claim['id']}&worker_id={claim['lease_owner']}&lease_epoch={claim['lease_epoch']}&incarnation={incarnation}"
        return self.call("PUT", f"/v1/artifacts/intents/{iid}/content?{q}", data=data, claim=claim)

    def register_for(self, claim, incarnation, iid):
        return self.call("POST", f"/v1/artifacts/intents/{iid}/register", {**self.claim_body(claim), "incarnation": incarnation}, claim=claim)

    def lying(self, manifest):
        return {"files": [{**manifest["files"][0], "path": "renamed.log"}, manifest["files"][1]]}


@studio_required
class SharedObjectLifecycleTests(TwoExecutionCase):
    def setUp(self):
        super().setUp()
        self.admit()  # execution 1 (job1 / runner-A)
        self.data, self.sha, self.size, self.manifest = self.make_bundle()
        self.store = art.open_store(self.settings)

    def register_valid_first(self):
        i1 = self.announce_for(self.claim1, "runner-A", self.sha, self.size, self.manifest).json()["id"]
        self.assertEqual(self.upload_for(self.claim1, "runner-A", i1, self.data).status_code, 200)
        self.assertEqual(self.register_for(self.claim1, "runner-A", i1).status_code, 200)

    def test_rejecting_another_executions_wrong_manifest_does_not_delete_the_shared_object(self):
        self.register_valid_first()
        claim2, inc2 = self.second()
        i2 = self.announce_for(claim2, inc2, self.sha, self.size, self.lying(self.manifest)).json()["id"]
        self.assertEqual(self.upload_for(claim2, inc2, i2, self.data).status_code, 200)
        r = self.register_for(claim2, inc2, i2)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "manifest_mismatch"))
        self.assertTrue(self.store.exists(self.workspace, self.sha), "execution 1's registered bytes must still exist")
        out = Path(tempfile.mkdtemp()) / "b"
        self.addCleanup(lambda: __import__("shutil").rmtree(out.parent, ignore_errors=True))
        self.store.get_to(self.workspace, self.sha, out)  # re-hashes: still the exact registered bytes
        self.assertEqual(out.read_bytes(), self.data)
        statuses = dict(self.conn.execute("SELECT job_id, status FROM artifact_intents").fetchall())
        self.assertEqual((statuses[self.claim1["id"]], statuses[claim2["id"]]), ("registered", "rejected"))

    def test_a_wrong_manifest_rejected_first_does_not_prevent_the_valid_registration(self):
        claim2, inc2 = self.second()
        i2 = self.announce_for(claim2, inc2, self.sha, self.size, self.lying(self.manifest)).json()["id"]
        self.upload_for(claim2, inc2, i2, self.data)
        self.assertEqual(self.register_for(claim2, inc2, i2).status_code, 422)
        self.assertTrue(self.store.exists(self.workspace, self.sha))
        self.register_valid_first()  # the honest execution publishes the same bytes afterwards: nothing was destroyed

    def test_corrupt_bytes_are_deleted_only_when_nothing_else_references_them(self):
        self.register_valid_first()
        claim2, inc2 = self.second()
        i2 = self.announce_for(claim2, inc2, self.sha, self.size, self.manifest).json()["id"]
        path = self.store.root / self.workspace / "sha256" / self.sha
        raw = bytearray(path.read_bytes())
        raw[len(raw) // 2] ^= 0xFF
        path.write_bytes(bytes(raw))  # the shared object is damaged AFTER execution 1 registered it
        r = self.register_for(claim2, inc2, i2)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "artifact_corrupt"))
        self.assertTrue(path.exists(), "evidence of the damage to a REGISTERED artifact is preserved, not deleted")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM registered_artifacts").fetchone()[0], 1)

    def test_concurrent_registration_and_rejection_never_lose_the_registered_object(self):
        for round_no in range(5):
            data, sha, size, manifest = self.make_bundle(content=f"round-{round_no}-".encode() * 30)
            claim2, inc2 = self.second(worker=f"wr{round_no}", incarnation=f"runner-r{round_no}")
            good = self.announce_for(self.claim1, "runner-A", sha, size, manifest).json()["id"]
            bad = self.announce_for(claim2, inc2, sha, size, self.lying(manifest)).json()["id"]
            self.upload_for(self.claim1, "runner-A", good, data)
            self.upload_for(claim2, inc2, bad, data)
            results = {}
            gate = threading.Barrier(2)

            def run(name, fn):
                gate.wait()
                results[name] = fn().status_code
            threads = [threading.Thread(target=run, args=("good", lambda: self.register_for(self.claim1, "runner-A", good))),
                       threading.Thread(target=run, args=("bad", lambda: self.register_for(claim2, inc2, bad)))]
            [t.start() for t in threads]
            [t.join(60) for t in threads]
            self.assertEqual(results, {"good": 200, "bad": 422}, f"round {round_no}")
            self.assertTrue(self.store.exists(self.workspace, sha), f"round {round_no}: the registered object must exist")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM registered_artifacts").fetchone()[0], 5)


@studio_required
class CrossJobAuthorityTests(TwoExecutionCase):
    def test_a_valid_token_for_one_job_can_never_complete_another_jobs_attempt(self):
        self.admit()
        intent = self.http_begin().json()["intent"]
        claim2, inc = self.new_job("w1")[1], "runner-A"  # same worker id, same epoch (1) and same incarnation as job 1
        self.assertEqual((claim2["lease_owner"], claim2["lease_epoch"]), (self.claim1["lease_owner"], self.claim1["lease_epoch"]))
        self.assertEqual(self.admit(claim=claim2, incarnation=inc).status_code, 200)
        body = {**self.claim_body(claim2), "outcome": "succeeded", "receipt": {"forged": True}, "incarnation": inc, "attempt_id": intent["attempt_id"]}
        r = self.call("POST", f"/v1/dispatch/{intent['id']}/complete", body, claim=claim2)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "not_the_dispatcher"))
        row = self.conn.execute("SELECT status, receipt_json FROM effect_intents").fetchone()
        self.assertEqual((row["status"], row["receipt_json"]), ("intent", None), "job 1's operation is untouched")
        ok = self.http_complete(intent, receipt=self.dispatch_to_provider(intent))
        self.assertEqual((ok.status_code, ok.json()["status"]), (200, "succeeded"), "the rightful job can still complete it")

    def test_the_python_contract_binds_the_job_too(self):
        self.admit()
        intent = self.http_begin().json()["intent"]
        _, claim2 = self.new_job("w1")
        with self.assertRaises(D.DispatchError) as caught:
            D.complete(self.conn, self.workspace, intent["id"], "succeeded", {}, job_id=claim2["id"], worker_id="w1", lease_epoch=1,
                       attempt_id=intent["attempt_id"])
        self.assertEqual(caught.exception.code, "not_the_dispatcher")

    def test_artifact_and_fact_calls_are_bound_to_their_own_job(self):
        self.admit()
        data, sha, size, manifest = self.make_bundle()
        i1 = self.announce_for(self.claim1, "runner-A", sha, size, manifest).json()["id"]
        claim2, inc = self.new_job("w1")[1], "runner-A"
        self.admit(claim=claim2, incarnation=inc)
        self.assertEqual(self.upload_for(claim2, inc, i1, data).status_code, 403, "job 2's token cannot publish job 1's artifact")
        self.assertEqual(self.register_for(claim2, inc, i1).status_code, 403)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM registered_artifacts").fetchone()[0], 0)
        wrong_token = self.call("POST", "/v1/executions/facts", {**self.claim_body(), "incarnation": "runner-A", "kind": "exit", "facts": {"x": 1}}, claim=claim2)
        self.assertEqual(wrong_token.status_code, 403, "a token for job 2 does not authorise a call that names job 1")


@studio_required
class BoundedExecutionTests(RunnerCase):
    def test_a_hosted_runner_that_asks_for_no_deadline_gets_the_policy_default(self):
        adm = self.admit().json()
        self.assertIsNotNone(adm["deadline_ts"])
        remaining = adm["deadline_ts"] - self.conn.execute("SELECT " + __import__("agentfabric.studio.db", fromlist=["x"]).epoch_sql(self.conn)).fetchone()[0]
        self.assertGreater(remaining, self.settings.default_deadline_seconds - 30)
        self.assertLessEqual(remaining, self.settings.default_deadline_seconds + 1)

    def test_a_deadline_above_the_maximum_is_refused_and_the_limit_is_not_negotiable_later(self):
        r = self.call("POST", "/v1/executions/admit", self.claim_body(incarnation="runner-A", deadline_seconds=86400 * 2))
        self.assertEqual(r.status_code, 422)
        too_long = self.call("POST", "/v1/executions/admit", self.claim_body(incarnation="runner-A", deadline_seconds=self.settings.max_deadline_seconds + 1))
        self.assertEqual(too_long.status_code, 422)  # refused by the request schema (hard ceiling) before the policy maximum
        low_max = Settings(**{**self.settings.__dict__, "max_deadline_seconds": 600})
        from agentfabric.studio.api import create_app
        from fastapi.testclient import TestClient
        client = TestClient(create_app(low_max), raise_server_exceptions=False)
        self.addCleanup(client.close)
        policy = client.post("/v1/executions/admit", json=self.claim_body(incarnation="runner-A", deadline_seconds=601), headers={
            "Authorization": f"Bearer {self.op_key}", "X-Execution-Token": self.token()})
        self.assertEqual((policy.status_code, policy.json()["error"]["code"]), (422, "invalid_deadline"), "the deployment's own maximum")
        self.assertEqual(self.admit(deadline=120).status_code, 200)
        self.assertEqual(self.admit(deadline=80000).json()["deadline_ts"], self.admit().json()["deadline_ts"], "never extended")

    def test_explicit_local_opt_in_allows_unbounded_execution_but_never_in_production(self):
        local = Settings(**{**self.settings.__dict__, "allow_unbounded_execution": True})
        from agentfabric.studio.api import create_app
        from fastapi.testclient import TestClient
        client = TestClient(create_app(local), raise_server_exceptions=False)
        self.addCleanup(client.close)
        r = client.post("/v1/executions/admit", json=self.claim_body(incarnation="runner-A"), headers={
            "Authorization": f"Bearer {self.op_key}", "X-Execution-Token": self.token()})
        self.assertEqual((r.status_code, r.json()["deadline_ts"]), (200, None), "the explicitly supported local behaviour")
        env = {"AGENTFABRIC_ENV": "production", "AGENTFABRIC_DATA_DIR": "/srv/af", "AGENTFABRIC_ALLOW_UNBOUNDED_EXECUTION": "1"}
        self.assertTrue(any("UNBOUNDED" in p for p in production_problems(load_settings(env))))
        self.assertFalse(Settings(data_dir=Path("/x")).allow_unbounded_execution, "bounded by default")

    def test_output_cannot_be_announced_or_registered_after_the_deadline(self):
        self.admit(deadline=600)
        self.conn.execute("UPDATE jobs SET deadline_ts=1 WHERE id=?", (self.claim1["id"],))
        body = {**self.claim_body(), "incarnation": "runner-A", "kind": "run_bundle", "sha256": "a" * 64, "size": 10,
                "manifest": {"files": [{"path": "a", "size": 10, "sha256": "b" * 64}]}}
        r = self.call("POST", "/v1/artifacts/intents", body)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "deadline_exceeded"))


@studio_required
class RunnerReportedEvidenceTests(RunnerCase):
    def test_authenticated_facts_are_labelled_runner_reported_and_never_attested(self):
        self.admit()
        forged = {**self.claim_body(), "incarnation": "runner-A", "kind": "attestation",
                  "facts": {"attested": True, "network_none": True, "read_only_rootfs": True, "verified_business_outcome": True}}
        r = self.call("POST", "/v1/executions/facts", forged)
        self.assertEqual(r.status_code, 201)
        view = r.json()
        self.assertEqual((view["provenance"], view["independently_verified"], view["attested"]), ("runner_reported", False, False))
        self.assertEqual(self.conn.execute("SELECT status FROM jobs WHERE id=?", (self.claim1["id"],)).fetchone()[0], "running",
                         "a fact never changes job state")

    def test_nothing_that_decides_assurance_reads_runner_facts(self):
        base = Path(__file__).resolve().parents[1] / "agentfabric" / "studio"
        for module in ("release.py", "contracts.py", "contract_service.py", "evals.py", "views.py", "verify.py", "evidence.py", "incidents.py", "repro.py"):
            self.assertNotIn("execution_facts", (base / module).read_text(), f"{module} must not treat runner facts as evidence")

    def test_registered_artifacts_prove_integrity_not_outcomes(self):
        self.admit()
        data, sha, size, manifest = TwoExecutionCase.make_bundle(self)
        iid = self.call("POST", "/v1/artifacts/intents", {**self.claim_body(), "incarnation": "runner-A", "kind": "run_bundle", "sha256": sha,
                                                         "size": size, "manifest": manifest}).json()["id"]
        q = f"job_id={self.claim1['id']}&worker_id=w1&lease_epoch=1&incarnation=runner-A"
        self.call("PUT", f"/v1/artifacts/intents/{iid}/content?{q}", data=data)
        view = self.call("POST", f"/v1/artifacts/intents/{iid}/register", {**self.claim_body(), "incarnation": "runner-A"}).json()
        self.assertEqual((view["provenance"], view["integrity_verified"], view["business_outcome_verified"]), ("runner_published", True, False))


@secrets_required
class HighAssuranceReleaseTests(ReleaseCase):
    """A release verified with a WORKSPACE credential must name the expected provider account and environment."""
    shared_provider_credentials = False
    secret_keys = "k1:" + __import__("base64").urlsafe_b64encode(b"2" * 32).decode().rstrip("=")

    def setUp(self):
        super().setUp()
        _, admin = create_key(self.conn, self.workspace, "operator", "secrets", permissions=["secrets"])
        from .test_contracts import TEST_KEY
        r = self.client.put("/v1/secrets/stripe_test_key", json={"kind": "stripe_test_key", "value": TEST_KEY},
                            headers={"Authorization": f"Bearer {admin}"})
        self.assertEqual((r.status_code, r.json()["account_verified"]), (200, True))

    def gate_with(self, **fields):
        spec = refund_contract()
        for item in spec["assertions"]:
            if item["type"] in ("receipt", "claim_matches_provider"):
                item.update(fields)
        contract = self.post("/v1/contracts", {"name": "hi-assurance", "spec": spec}).json()
        self.post("/v1/suites", {"name": "support-release", "spec": {"contracts": [contract["id"]], "thresholds": {}}})
        self.version("rev-h")
        for _ in range(3):
            self.run_agent("rev-h")
        return self.gate("--candidate", "rev-h")

    def test_without_the_expected_account_and_environment_the_release_is_insufficient_not_pass(self):
        code, report, _ = self.gate_with()
        self.assertEqual((code, report["outcome"]), (3, "insufficient_evidence"))
        self.assertIn("provider_account", " ".join(report["findings"]))

    def test_with_the_provider_confirmed_account_and_environment_it_passes(self):
        code, report, _ = self.gate_with(provider_account=self.double.account_id, environment="test")
        self.assertEqual((code, report["outcome"]), (0, "pass"), report["findings"])

    def test_the_wrong_account_never_passes(self):
        code, report, _ = self.gate_with(provider_account="acct_1WRONGacct", environment="test")
        self.assertNotEqual(report["outcome"], "pass")


if __name__ == "__main__":
    unittest.main()
