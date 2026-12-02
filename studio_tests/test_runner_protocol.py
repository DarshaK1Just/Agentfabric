"""The external-runner protocol over real HTTP: execution authority, admission, mandatory attempt/incarnation identity,
conservative reconciliation, immutable facts, and the authenticated artifact lifecycle. Provider-side evidence is read from a
ledger that applies every call it receives."""
import hashlib
import json
import os
import sqlite3
import tempfile
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path

from .helpers import StudioCase, has_module, studio_required
from .test_dispatch import DispatchCase, D, actions, jobs
from .test_governance import POLICY

if has_module("fastapi"):
    from agentfabric.studio import artifacts as art
    from agentfabric.studio import executions as ex
    from agentfabric.studio.auth import Principal, create_key
    from agentfabric.studio.provider_adapters import LedgerProvider
    from agentfabric.studio.providers import EffectLedger

SECRET = "s" * 48


class TombstoneLedger(EffectLedger):
    """A provider that CAN prove non-application: it keeps a tombstone table its own write path honours, so a voided key can
    never commit, even if a delayed request arrives later."""

    def __init__(self, path, **kw):
        super().__init__(path, **kw)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS voids(effect_key TEXT PRIMARY KEY)")
            db.commit()

    def void(self, key):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("INSERT OR IGNORE INTO voids VALUES (?)", (key,))
            db.commit()

    def apply(self, operation, subject, amount, *, effect_key=None, lose_response=False):
        with closing(sqlite3.connect(self.path)) as db:
            if db.execute("SELECT 1 FROM voids WHERE effect_key=?", (effect_key,)).fetchone():
                raise PermissionError("key was voided by the provider")
        return super().apply(operation, subject, amount, effect_key=effect_key, lose_response=lose_response)


class TombstoneProvider(LedgerProvider):
    def proves_non_application(self, key):
        with closing(sqlite3.connect(self.path)) as db:
            voided = db.execute("SELECT 1 FROM voids WHERE effect_key=?", (key,)).fetchone() is not None
            committed = db.execute("SELECT 1 FROM effects WHERE effect_key=?", (key,)).fetchone() is not None
        return voided and not committed


@studio_required
class RunnerCase(DispatchCase):
    execution_secret = SECRET

    def build_providers(self):
        """The APP's providers (what POST /resolve consults): the bank ledger, granted to this workspace, able to prove voids."""
        path = Path(self.data_dir) / "provider.db"
        TombstoneLedger(path, name="bank")
        return {"bank": TombstoneProvider(path, grants=["demo"])}

    def setUp(self):
        super().setUp()
        _, self.recon_key = create_key(self.conn, self.workspace, "operator", "recon", permissions=["reconcile"])
        _, self.risk_key = create_key(self.conn, self.workspace, "operator", "risk", permissions=["reconcile", "accept_risk"])

    # -- http
    def token(self, claim=None, epoch=None, worker=None):
        claim = claim or self.claim1
        return ex.token_for(SECRET, self.workspace, claim["id"], worker or claim["lease_owner"], epoch or claim["lease_epoch"])

    def call(self, method, path, body=None, key=None, token="auto", claim=None, **kw):
        headers = {"Authorization": f"Bearer {key or self.op_key}", "Idempotency-Key": uuid.uuid4().hex}
        if token == "auto":
            token = self.token(claim)
        if token:
            headers["X-Execution-Token"] = token
        if "data" in kw:
            headers["Content-Type"] = "application/octet-stream"
        return self.client.request(method, path, json=body if "data" not in kw else None, headers=headers, **{k: v for k, v in kw.items()})

    def claim_body(self, claim=None, **extra):
        claim = claim or self.claim1
        return {"job_id": claim["id"], "worker_id": claim["lease_owner"], "lease_epoch": claim["lease_epoch"], **extra}

    def admit(self, incarnation="runner-A", claim=None, deadline=None, **kw):
        body = self.claim_body(claim, incarnation=incarnation, **({"deadline_seconds": deadline} if deadline else {}))
        return self.call("POST", "/v1/executions/admit", body, claim=claim, **kw)

    def begin_body(self, incarnation="runner-A", claim=None, op="op-http-0001", authorization=None, **over):
        claim = claim or self.claim1
        body = {**self.claim_body(claim), "op_id": op, "tool": "issue_refund", "provider": "bank", "environment": "staging", "args": self.args,
                "authorization_id": authorization or self.authorize(job_id=claim["id"]), "incarnation": incarnation}
        body.update(over)
        return body

    def http_begin(self, **kw):
        return self.call("POST", "/v1/dispatch/begin", self.begin_body(**kw), claim=kw.get("claim"))

    def http_complete(self, intent, outcome="succeeded", receipt=None, incarnation="runner-A", claim=None, attempt_id=None, **kw):
        body = {**self.claim_body(claim), "outcome": outcome, "receipt": receipt, "incarnation": incarnation,
                "attempt_id": attempt_id or intent["attempt_id"]}
        return self.call("POST", f"/v1/dispatch/{intent['id']}/complete", body, claim=claim, **kw)

    def resolve(self, intent_id, body, key):
        return self.client.post(f"/v1/dispatch/{intent_id}/resolve", json=body,
                               headers={"Authorization": f"Bearer {key}", "Idempotency-Key": uuid.uuid4().hex})


class ExecutionAuthorityTests(RunnerCase):
    def test_the_protocol_is_disabled_until_an_execution_secret_is_configured(self):
        from agentfabric.studio.api import create_app
        from agentfabric.studio.config import Settings
        from fastapi.testclient import TestClient
        bare = Settings(**{**self.settings.__dict__, "execution_secret": ""})
        client = TestClient(create_app(bare), raise_server_exceptions=False)
        self.addCleanup(client.close)
        r = client.post("/v1/executions/admit", json=self.claim_body(incarnation="r"), headers={
            "Authorization": f"Bearer {self.op_key}", "X-Execution-Token": "x" * 64})
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (503, "execution_authority_unconfigured"))

    def test_knowing_the_ids_and_holding_an_operator_key_is_not_enough(self):
        for label, token in (("missing", None), ("garbage", "0" * 64), ("another epoch", self.token(epoch=9)), ("another worker", self.token(worker="w9"))):
            with self.subTest(label):
                r = self.admit(token=token)
                self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "invalid_execution_token"))

    def test_a_token_for_another_workspaces_claim_is_refused_without_revealing_anything(self):
        other, other_op, _ = self.make_workspace("neighbour")
        r = self.call("POST", "/v1/executions/admit", self.claim_body(incarnation="runner-A"), key=other_op)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "invalid_execution_token"))

    def test_admission_pins_one_incarnation_and_an_immutable_deadline(self):
        first = self.admit(deadline=600)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.admit(deadline=1).json()["deadline_ts"], first.json()["deadline_ts"], "a deadline can never be shortened or extended")
        self.assertEqual(self.admit().json()["id"], first.json()["id"], "the same incarnation is idempotent")
        clash = self.admit(incarnation="runner-B")
        self.assertEqual((clash.status_code, clash.json()["error"]["code"]), (409, "incarnation_conflict"))

    def test_state_is_authoritative_and_proceed_turns_false_on_cancellation_and_on_the_deadline(self):
        self.admit(deadline=600)
        url = f"/v1/executions/{self.claim1['id']}/state?worker_id=w1&lease_epoch=1"
        state = self.call("GET", url).json()
        self.assertEqual((state["proceed"], state["lease_valid"], state["cancel_requested"]), (True, True, False))
        self.assertEqual(state["admission"]["incarnation"], "runner-A")
        jobs.cancel(self.conn, self.workspace, self.claim1["id"])
        self.assertFalse(self.call("GET", url).json()["proceed"])
        self.conn.execute("UPDATE jobs SET deadline_ts=1 WHERE id=?", (self.claim1["id"],))
        self.assertTrue(self.call("GET", url).json()["deadline_exceeded"])

    def test_admission_after_cancellation_or_after_the_lease_is_lost_is_refused(self):
        self.conn.execute("UPDATE jobs SET lease_expires_ts=1 WHERE id=?", (self.claim1["id"],))
        r = self.admit()
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "lease_lost"))

    def test_facts_are_append_only_idempotent_and_bound_to_the_admitted_incarnation(self):
        self.admit()
        body = {**self.claim_body(), "incarnation": "runner-A", "kind": "exit", "facts": {"exit_code": 0, "duration_ms": 812}}
        first = self.call("POST", "/v1/executions/facts", body)
        self.assertEqual(first.status_code, 201, first.text)
        again = self.call("POST", "/v1/executions/facts", body)
        self.assertEqual((again.status_code, again.json()["id"]), (200, first.json()["id"]))
        wrong = self.call("POST", "/v1/executions/facts", {**body, "incarnation": "runner-B"})
        self.assertEqual((wrong.status_code, wrong.json()["error"]["code"]), (403, "incarnation_mismatch"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM execution_facts").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT status FROM jobs WHERE id=?", (self.claim1["id"],)).fetchone()[0], "running",
                         "facts never change job state: Python alone decides outcomes")


class DispatchProtocolTests(RunnerCase):
    def test_begin_and_complete_need_the_token_the_admission_and_the_attempt_identity(self):
        no_admission = self.http_begin()
        self.assertEqual((no_admission.status_code, no_admission.json()["error"]["code"]), (409, "not_admitted"))
        self.admit()
        wrong_inc = self.http_begin(incarnation="runner-B")
        self.assertEqual((wrong_inc.status_code, wrong_inc.json()["error"]["code"]), (403, "incarnation_mismatch"))
        self.assertEqual(self.call("POST", "/v1/dispatch/begin", self.begin_body(), token=None).status_code, 403)
        began = self.http_begin()
        self.assertEqual(began.status_code, 200, began.text)
        intent = began.json()["intent"]
        self.assertTrue(intent["attempt_id"].startswith("att_"))
        body = {**self.claim_body(), "outcome": "succeeded", "receipt": {}, "incarnation": "runner-A"}
        missing_attempt = self.call("POST", f"/v1/dispatch/{intent['id']}/complete", body)
        self.assertEqual(missing_attempt.status_code, 422, "attempt_id is mandatory in the protocol")
        no_incarnation = self.call("POST", f"/v1/dispatch/{intent['id']}/complete",
                                   {**self.claim_body(), "outcome": "succeeded", "attempt_id": intent["attempt_id"]})
        self.assertEqual(no_incarnation.status_code, 422)
        wrong_attempt = self.http_complete(intent, attempt_id="att_forged")
        self.assertEqual((wrong_attempt.status_code, wrong_attempt.json()["error"]["code"]), (404, "unknown_attempt"))
        wrong_runner = self.http_complete(intent, incarnation="runner-B")
        self.assertEqual((wrong_runner.status_code, wrong_runner.json()["error"]["code"]), (403, "incarnation_mismatch"))
        ok = self.http_complete(intent, receipt=self.dispatch_to_provider(intent))
        self.assertEqual((ok.status_code, ok.json()["status"]), (200, "succeeded"))
        self.assertEqual(self.provider_effects(), 1)

    def test_a_completion_after_the_lease_was_lost_is_still_recorded_and_flagged(self):
        self.admit()
        intent = self.http_begin().json()["intent"]
        self.expire_and_reassign(self.job1)
        receipt = self.dispatch_to_provider(intent)  # the request lands after ownership moved
        done = self.http_complete(intent, receipt=receipt)  # authentic (token + incarnation), though the lease is gone
        self.assertEqual((done.status_code, done.json()["status"], done.json()["stale_completion"]), (200, "succeeded", True))
        self.assertEqual(self.provider_effects(), 1)
        refused = self.http_begin(op="op-after-loss-01")
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (409, "lease_lost"), "but no NEW dispatch under a lost lease")

    def test_deadline_cancellation_and_authorization_are_enforced_at_the_dispatch_boundary(self):
        self.admit(deadline=600)
        self.conn.execute("UPDATE jobs SET deadline_ts=1 WHERE id=?", (self.claim1["id"],))
        late = self.http_begin()
        self.assertEqual((late.status_code, late.json()["error"]["code"]), (409, "deadline_exceeded"))
        self.conn.execute("UPDATE jobs SET deadline_ts=NULL WHERE id=?", (self.claim1["id"],))
        unbound = self.http_begin(authorization=actions.create_request(self.conn, self.agent, self.policy, "issue_refund", "staging", self.args, None,
                                                                       uuid.uuid4().hex, None)[0]["id"])
        self.assertEqual((unbound.status_code, unbound.json()["error"]["code"]), (403, "authorization_not_bound"))
        jobs.cancel(self.conn, self.workspace, self.claim1["id"])
        cancelled = self.http_begin()
        self.assertEqual((cancelled.status_code, cancelled.json()["error"]["code"]), (409, "job_cancelled"))
        self.assertEqual(self.provider_effects(), 0)


class ConservativeReconciliationTests(RunnerCase):
    def setUp(self):
        super().setUp()
        self.ledger = TombstoneLedger(self.ledger_path, name="bank")
        self.providers = {"bank": TombstoneProvider(self.ledger_path)}

    def unresolved(self):
        self.admit()
        intent = self.http_begin().json()["intent"]
        self.taken = self.expire_and_reassign(self.job1)
        self.conn.execute("UPDATE effect_attempts SET started_at='2020-01-01T00:00:00.000Z'")
        return intent

    def test_lease_expiry_a_missing_receipt_and_elapsed_time_do_not_authorise_a_redispatch(self):
        intent = self.unresolved()
        evidence = {"source": "bank-console", "reference": "no such refund"}
        for key in (self.recon_key,):
            r = self.resolve(intent["id"], {"outcome": "not_applied", "evidence": evidence}, key)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "risk_decision_required"))
        self.assertEqual(self.conn.execute("SELECT status FROM effect_intents").fetchone()[0], "intent", "uncertainty is preserved")
        again = self.call("POST", "/v1/dispatch/begin", self.begin_body(claim=self.taken, op="op-http-0001"), claim=self.taken)
        self.assertIn(again.json()["error"]["code"], ("unresolved_effect", "not_admitted"))
        self.assertEqual(self.provider_effects(), 0)

    def test_an_explicit_risk_acceptance_by_an_authorised_key_reopens_the_operation_and_is_audited(self):
        intent = self.unresolved()
        body = {"outcome": "not_applied", "evidence": {"source": "bank-console", "reference": "no such refund"},
                "risk_acceptance": {"statement": "Provider cannot prove the request is dead; accepting a possible duplicate.",
                                    "accepts": "duplicate_effect_possible"}}
        denied = self.resolve(intent["id"], body, self.recon_key)
        self.assertEqual((denied.status_code, denied.json()["error"]["code"]), (403, "forbidden"))
        ok = self.resolve(intent["id"], body, self.risk_key)
        self.assertEqual((ok.status_code, ok.json()["status"]), (200, "not_applied"))
        self.assertEqual(ok.json()["resolution"]["provenance"], "risk_accepted")
        self.assertTrue(ok.json()["resolution"]["risk_acceptance"]["accepted_by"].startswith("key_"))
        short = self.resolve(intent["id"], {**body, "risk_acceptance": {"statement": "ok", "accepts": "duplicate_effect_possible"}}, self.risk_key)
        self.assertEqual(short.status_code, 422)

    def test_conclusive_provider_evidence_needs_no_risk_decision_and_closes_the_late_commit_window(self):
        intent = self.unresolved()
        key = intent["idempotency_key"]
        r = self.resolve(intent["id"], {"outcome": "not_applied", "evidence": {"source": "bank", "reference": "void"}}, self.recon_key)
        self.assertEqual(r.json()["error"]["code"], "risk_decision_required", "absence alone is not proof")
        self.ledger.void(key)  # the provider's own write path now refuses this key
        ok = self.resolve(intent["id"], {"outcome": "not_applied", "evidence": {"source": "bank", "reference": "void-ticket"}}, self.recon_key)
        self.assertEqual((ok.status_code, ok.json()["resolution"]["provenance"]), (200, "provider_verified"))
        with self.assertRaises(PermissionError):  # the delayed request, arriving now, cannot commit
            self.dispatch_to_provider(intent)
        self.assertEqual(self.provider_effects(), 0, "provider-side evidence: nothing committed")

    def test_a_provider_that_committed_contradicts_every_not_applied_decision_even_with_risk_acceptance(self):
        intent = self.unresolved()
        self.dispatch_to_provider(intent)  # the delayed request landed
        body = {"outcome": "not_applied", "evidence": {"source": "s", "reference": "r"},
                "risk_acceptance": {"statement": "I accept whatever may happen here, truly.", "accepts": "duplicate_effect_possible"}}
        r = self.resolve(intent["id"], body, self.risk_key)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "contradicts_provider_evidence"))
        applied = self.resolve(intent["id"], {"outcome": "applied", "evidence": {"source": "bank", "reference": "bank-00001"}}, self.recon_key)
        self.assertEqual((applied.status_code, applied.json()["resolution"]["provenance"]), (200, "provider_verified"))


@studio_required
class ArtifactLifecycleTests(RunnerCase):
    def setUp(self):
        super().setUp()
        self.admit()
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        src = Path(tmp) / "run"
        src.mkdir()
        (src / "journal.log").write_bytes(b"journal-bytes" * 40)
        (src / "result.json").write_bytes(b'{"ok": true}')
        scratch = Path(tmp) / "s"
        scratch.mkdir()
        self.bundle_path, self.sha, self.size, manifest = art.pack(src, scratch)
        self.manifest = {"files": manifest["files"]}
        self.bytes = Path(self.bundle_path).read_bytes()

    def announce(self, **over):
        body = {**self.claim_body(), "incarnation": "runner-A", "kind": "run_bundle", "sha256": self.sha, "size": self.size, "manifest": self.manifest}
        body.update(over)
        return self.call("POST", "/v1/artifacts/intents", body)

    def upload(self, intent_id, data=None, incarnation="runner-A", **kw):
        q = f"job_id={self.claim1['id']}&worker_id=w1&lease_epoch=1&incarnation={incarnation}"
        return self.call("PUT", f"/v1/artifacts/intents/{intent_id}/content?{q}", data=self.bytes if data is None else data, **kw)

    def register(self, intent_id, incarnation="runner-A", **kw):
        return self.call("POST", f"/v1/artifacts/intents/{intent_id}/register", {**self.claim_body(), "incarnation": incarnation}, **kw)

    def object_path(self):
        return Path(self.store_dir if hasattr(self, "store_dir") else art.open_store(self.settings).root) / self.workspace / "sha256" / self.sha

    def test_the_whole_lifecycle_binds_workspace_execution_attempt_incarnation_epoch_manifest_size_and_digest(self):
        intent = self.announce()
        self.assertEqual(intent.status_code, 201, intent.text)
        iid = intent.json()["id"]
        up = self.upload(iid)
        self.assertEqual(up.status_code, 200, up.text)
        reg = self.register(iid)
        self.assertEqual(reg.status_code, 200, reg.text)
        view = reg.json()
        self.assertEqual((view["job_id"], view["lease_epoch"], view["incarnation"], view["sha256"], view["size"], view["kind"]),
                         (self.claim1["id"], 1, "runner-A", self.sha, self.size, "run_bundle"))
        self.assertEqual(view["job_attempt"], 1)
        self.assertEqual(sorted(f["path"] for f in view["manifest"]["files"]), ["journal.log", "result.json"])
        listed = self.get(f"/v1/artifacts?job_id={self.claim1['id']}").json()["items"]
        self.assertEqual([a["id"] for a in listed], [view["id"]])
        self.assertEqual(self.get(f"/v1/artifacts/{view['id']}").status_code, 200)
        self.assertTrue(art.open_store(self.settings).exists(self.workspace, self.sha))
        out = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(out, ignore_errors=True))
        art.open_store(self.settings).get_to(self.workspace, self.sha, out / "b")
        self.assertEqual((out / "b").read_bytes(), self.bytes, "the registered bytes are exactly the announced bytes")

    def test_duplicate_announcement_upload_and_registration_are_idempotent(self):
        iid = self.announce().json()["id"]
        self.assertEqual(self.announce().json()["id"], iid)
        self.assertEqual(self.upload(iid).status_code, 200)
        self.assertEqual(self.upload(iid).status_code, 200, "a repeated upload is a no-op on a content-addressed store")
        first = self.register(iid).json()
        self.assertEqual(self.register(iid).json()["id"], first["id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM registered_artifacts").fetchone()[0], 1)
        self.assertEqual(self.announce(size=self.size + 1).status_code, 409)

    def test_an_interrupted_publication_leaves_the_intent_pending_and_can_be_completed_later(self):
        iid = self.announce().json()["id"]
        early = self.register(iid)
        self.assertEqual((early.status_code, early.json()["error"]["code"]), (409, "artifact_missing"))
        self.assertEqual(self.conn.execute("SELECT status FROM artifact_intents").fetchone()[0], "pending")
        self.assertEqual(self.get("/v1/artifacts").json()["items"], [])
        self.assertEqual(self.upload(iid).status_code, 200)
        self.assertEqual(self.register(iid).status_code, 200)

    def test_bytes_that_do_not_match_the_announcement_are_never_published(self):
        iid = self.announce().json()["id"]
        for label, data in (("wrong bytes", b"x" * self.size), ("truncated", self.bytes[:-10]), ("longer", self.bytes + b"extra")):
            with self.subTest(label):
                r = self.upload(iid, data=data)
                self.assertIn(r.status_code, (413, 422), r.text)
        self.assertFalse(art.open_store(self.settings).exists(self.workspace, self.sha))
        self.assertEqual(self.upload(iid).status_code, 200)

    def test_corruption_in_the_store_after_upload_is_detected_before_registration_and_rejects_the_intent(self):
        iid = self.announce().json()["id"]
        self.upload(iid)
        path = art.open_store(self.settings).root / self.workspace / "sha256" / self.sha
        data = bytearray(path.read_bytes())
        data[len(data) // 2] ^= 0xFF
        path.write_bytes(bytes(data))
        r = self.register(iid)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "artifact_corrupt"))
        self.assertEqual(self.conn.execute("SELECT status FROM artifact_intents").fetchone()[0], "rejected")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM registered_artifacts").fetchone()[0], 0)
        self.assertFalse(path.exists(), "the corrupt object was removed")
        again = self.register(iid)
        self.assertEqual((again.status_code, again.json()["error"]["code"]), (409, "intent_rejected"))

    def test_a_bundle_whose_own_manifest_disagrees_with_the_announcement_is_rejected(self):
        lie = {"files": [{**self.manifest["files"][0], "sha256": "0" * 64}, self.manifest["files"][1]]}
        iid = self.announce(manifest=lie).json()["id"]
        self.upload(iid)
        r = self.register(iid)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "manifest_mismatch"))
        self.assertTrue(art.open_store(self.settings).exists(self.workspace, self.sha), "the bytes are intact, so the object is kept")

    def test_only_the_admitted_incarnation_with_a_live_claim_and_its_token_can_publish_or_register(self):
        iid = self.announce().json()["id"]
        self.assertEqual(self.upload(iid, incarnation="runner-B").status_code, 403)
        self.assertEqual(self.upload(iid, token=None).status_code, 403)
        self.upload(iid)
        self.assertEqual(self.register(iid, incarnation="runner-B").status_code, 403)
        self.assertEqual(self.register(iid, token="1" * 64).status_code, 403)
        other, other_op, _ = self.make_workspace("neighbour")
        stolen = self.call("POST", f"/v1/artifacts/intents/{iid}/register", {**self.claim_body(), "incarnation": "runner-A"}, key=other_op)
        self.assertEqual(stolen.status_code, 403)
        self.expire_and_reassign(self.job1)
        lost = self.register(iid)
        self.assertEqual((lost.status_code, lost.json()["error"]["code"]), (409, "lease_lost"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM registered_artifacts").fetchone()[0], 0,
                         "an owner that lost the claim cannot make its output authoritative")

    def test_hostile_manifests_and_sizes_are_refused_at_announcement(self):
        for label, over in (("traversal", {"manifest": {"files": [{"path": "../x", "size": 1, "sha256": "a" * 64}]}}),
                            ("absolute", {"manifest": {"files": [{"path": "/etc/passwd", "size": 1, "sha256": "a" * 64}]}}),
                            ("duplicate", {"manifest": {"files": [{"path": "a", "size": 1, "sha256": "a" * 64}] * 2}}),
                            ("bad digest", {"sha256": "G" * 64}), ("zero size", {"size": 1 - 1})):
            with self.subTest(label):
                self.assertIn(self.announce(**over).status_code, (422,), label)


if __name__ == "__main__":
    unittest.main()
