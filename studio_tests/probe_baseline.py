"""CHARACTERISATION PROBES for the frozen baseline (PR #13). Not tests: they assert nothing about desirability, they RECORD what the
code does today, one `PROBE {...}` JSON line per observation, so an independent reviewer can decide. Not collected by discovery.

    AGENTFABRIC_REQUIRE_FULL=1 python -m unittest studio_tests.probe_baseline -v 2>&1 | grep '^PROBE'
    (add AGENTFABRIC_TEST_DATABASE_URL=... AGENTFABRIC_STUDIO_TEST_BACKEND=postgres for PostgreSQL)
"""
import json
import time
import unittest
from pathlib import Path

from .helpers import has_module, secrets_required, studio_required
from .test_review_corrections import TwoExecutionCase, RunnerCase, art, ex, jobs, D
from .test_contracts import refund_contract

if has_module("fastapi"):
    from agentfabric.studio.auth import create_key


def probe(name, **observed):
    print("PROBE " + json.dumps({"probe": name, **observed}, sort_keys=True, default=str), flush=True)


@studio_required
class DeadlineAndIntegrityProbes(TwoExecutionCase):
    def setUp(self):
        super().setUp()
        self.admit(deadline=600)
        self.data, self.sha, self.size, self.manifest = self.make_bundle()

    def test_p1_deadline_during_upload_and_final_registration(self):
        iid = self.announce_for(self.claim1, "runner-A", self.sha, self.size, self.manifest).json()["id"]
        self.conn.execute("UPDATE jobs SET deadline_ts=1 WHERE id=?", (self.claim1["id"],))  # the deadline passes AFTER the announcement
        up = self.upload_for(self.claim1, "runner-A", iid, self.data)
        probe("P1a upload after the deadline", status=up.status_code, error=(up.json().get("error") or {}).get("code"),
              object_stored=art.open_store(self.settings).exists(self.workspace, self.sha))
        reg = self.register_for(self.claim1, "runner-A", iid)
        probe("P1b register after the deadline", status=reg.status_code, error=(reg.json().get("error") or {}).get("code"))
        # deadline passing DURING verification: it passes after the early check and before the fenced insert
        self.conn.execute("UPDATE jobs SET deadline_ts=NULL WHERE id=?", (self.claim1["id"],))
        data2, sha2, size2, manifest2 = self.make_bundle(content=b"second-" * 50)
        i2 = self.announce_for(self.claim1, "runner-A", sha2, size2, manifest2).json()["id"]
        self.upload_for(self.claim1, "runner-A", i2, data2)
        real = art.unpack

        def slow(path, dest):
            out = real(path, dest)
            self.conn.execute("UPDATE jobs SET deadline_ts=1 WHERE id=?", (self.claim1["id"],))
            return out
        art.unpack = slow
        try:
            late = self.register_for(self.claim1, "runner-A", i2)
        finally:
            art.unpack = real
        probe("P1c deadline passes during verification", status=late.status_code, error=(late.json().get("error") or {}).get("code"),
              registered=self.conn.execute("SELECT COUNT(*) FROM registered_artifacts WHERE sha256=?", (sha2,)).fetchone()[0])

    def test_p2_integrity_at_registration_versus_current_integrity(self):
        iid = self.announce_for(self.claim1, "runner-A", self.sha, self.size, self.manifest).json()["id"]
        self.upload_for(self.claim1, "runner-A", iid, self.data)
        view = self.register_for(self.claim1, "runner-A", iid).json()
        path = art.open_store(self.settings).root / self.workspace / "sha256" / self.sha
        raw = bytearray(path.read_bytes())
        raw[len(raw) // 2] ^= 0xFF
        path.write_bytes(bytes(raw))  # the stored bytes are damaged AFTER registration
        again = self.get(f"/v1/artifacts/{view['id']}")
        probe("P2 registered artifact after its bytes were damaged", status=again.status_code, integrity_verified=again.json().get("integrity_verified"),
              business_outcome_verified=again.json().get("business_outcome_verified"),
              current_integrity_check_available=any("verify" in p for p in self.client.get("/v1/openapi.json").json()["paths"] if "/artifacts" in p))
        try:
            art.open_store(self.settings).get_to(self.workspace, self.sha, Path(self.data_dir) / "probe.out")
            current = "intact"
        except art.ArtifactCorrupt:
            current = "corrupt"
        probe("P2 what the store itself says now", current=current)


@secrets_required
class HighAssuranceThresholdProbe(__import__("studio_tests.test_release", fromlist=["ReleaseCase"]).ReleaseCase):
    shared_provider_credentials = False
    secret_keys = "k1:" + __import__("base64").urlsafe_b64encode(b"3" * 32).decode().rstrip("=")

    def test_p3_high_assurance_when_require_object_authority_is_disabled(self):
        _, admin = create_key(self.conn, self.workspace, "operator", "secrets", permissions=["secrets"])
        from .test_contracts import TEST_KEY
        self.client.put("/v1/secrets/stripe_test_key", json={"kind": "stripe_test_key", "value": TEST_KEY}, headers={"Authorization": f"Bearer {admin}"})
        spec = refund_contract()
        for item in spec["assertions"]:
            item.pop("authority", None)  # no object binding, no account, no environment
        contract = self.post("/v1/contracts", {"name": "weak", "spec": spec}).json()
        outcomes = {}
        for flag in (True, False):
            self.post("/v1/suites", {"name": f"s{flag}", "spec": {"contracts": [contract["id"]], "thresholds": {"require_object_authority": flag}}})
        self.version("rev-p3")
        for _ in range(3):
            self.run_agent("rev-p3")
        for flag in (True, False):
            import io, os
            from agentfabric.studio import gate
            path = os.path.join(self.data_dir, f"r{flag}.json")
            gate.run(["check", "--suite", f"s{flag}", "--agent", "support-bot", "--candidate", "rev-p3", "--report", path], transport=self.transport(), out=io.StringIO())
            outcomes[f"require_object_authority={flag}"] = json.load(open(path))["outcome"]
        probe("P3 workspace credential, no authority/account/environment declared", **outcomes)


@studio_required
class LeaseReassignmentProbe(TwoExecutionCase):
    def test_p4_runner_after_the_queue_reassigns_its_expired_lease(self):
        self.admit()
        intent = self.http_begin().json()["intent"]  # an effect is in flight under epoch 1
        taken = self.expire_and_reassign(self.job1)  # the Python queue gives the job to worker w2 at epoch 2
        old_token_state = self.call("GET", f"/v1/executions/{self.claim1['id']}/state?worker_id=w1&lease_epoch=1")
        old_begin = self.http_begin(op="op-after-reassign")
        old_done = self.http_complete(intent, receipt=self.dispatch_to_provider(intent))
        old_artifact = self.announce_for(self.claim1, "runner-A", *self.make_bundle()[1:])
        probe("P4a old runner, old epoch", state=old_token_state.status_code, begin=old_begin.status_code,
              begin_error=(old_begin.json().get("error") or {}).get("code"), completion=old_done.status_code,
              completion_stale=old_done.json().get("stale_completion"), artifact_announce=old_artifact.status_code,
              artifact_error=(old_artifact.json().get("error") or {}).get("code"))
        new_admit = self.admit(incarnation="runner-B", claim=taken)
        new_state = self.call("GET", f"/v1/executions/{taken['id']}/state?worker_id=w2&lease_epoch=2", claim=taken)
        same_op = self.call("POST", "/v1/dispatch/begin", self.begin_body(incarnation="runner-B", claim=taken), claim=taken)
        probe("P4b new owner, new epoch, new incarnation", admit=new_admit.status_code, state=new_state.status_code,
              proceed=new_state.json().get("proceed"), begin_same_operation=same_op.status_code,
              begin_error=(same_op.json().get("error") or {}).get("code"), decision=(same_op.json().get("decision")))


if __name__ == "__main__":
    unittest.main()
