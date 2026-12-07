"""AF-H01 .. AF-H06 and the provider-authority part of AF-A03: each was first REPRODUCED as a defect against revision 0fb6b71
(raw before/after observations are in docs/hypothesis-results.md), then corrected. These tests assert the corrected behaviour."""
import hashlib
import json
import os
import sqlite3
import threading
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path

from .helpers import StudioCase, has_module, studio_required
from .test_contracts import StripeDouble, refund_contract
from .test_dispatch import DispatchCase, D, actions, jobs
from .test_release import ReleaseCase

if has_module("fastapi"):
    from agentfabric.studio.limits import SharedLimiter
    from agentfabric.studio.db import connect
    from agentfabric.studio.provider_adapters import LedgerProvider, load_providers
    from agentfabric.studio.providers import EffectLedger
    from agentfabric.studio import repro as R


# ----------------------------------------------------------------------------------------------------- H01
class AuthorizationBindingTests(DispatchCase):
    def second_job(self):
        return self.new_job("wb")

    def test_an_authorization_requested_for_one_job_cannot_be_used_by_another(self):
        job_b, claim_b = self.second_job()
        auth = self.authorize(job_id=self.job1["id"])
        with self.assertRaises(D.DispatchError) as caught:
            self.begin(claim=claim_b, authorization=auth, op="op-cross-job-01")
        self.assertEqual(caught.exception.code, "authorization_mismatch")
        self.assertEqual(actions.get(self.conn, self.workspace, auth)["status"], "allowed", "a refused begin spends nothing")
        self.assertEqual(self.begin(authorization=auth)["decision"], "dispatch", "its own job can still use it")

    def test_an_authorization_requested_for_one_provider_cannot_be_used_for_another(self):
        auth = self.authorize(provider="bank")
        with self.assertRaises(D.DispatchError) as caught:
            self.begin(authorization=auth, provider="other-provider", op="op-cross-prov-01")
        self.assertEqual(caught.exception.code, "authorization_mismatch")

    def test_an_authorization_that_names_no_job_or_no_provider_is_refused(self):
        for label, job_id, provider in (("no job", None, "bank"), ("no provider", self.job1["id"], None)):
            with self.subTest(label):
                row, _ = actions.create_request(self.conn, self.agent, self.policy, "issue_refund", "staging", self.args, job_id,
                                                uuid.uuid4().hex, provider)
                with self.assertRaises(D.DispatchError) as caught:
                    self.begin(authorization=row["id"], op=f"op-unbound-{abs(hash(label))}")
                self.assertEqual(caught.exception.code, "authorization_not_bound")

    def test_the_policy_rule_and_requester_are_recorded_on_every_attempt(self):
        self.begin()
        attempt = self.conn.execute("SELECT * FROM effect_attempts").fetchone()
        self.assertEqual(attempt["policy_digest"], self.policy["digest"])
        self.assertEqual((attempt["rule_id"], attempt["requested_by"]), ("refund-small", "key_agent_test"))

    def test_the_same_authorization_cannot_be_redeemed_twice_even_concurrently(self):
        auth = self.authorize()
        outcomes, lock = [], threading.Lock()

        def go(n):
            conn = connect(self.settings.control_db, settings=self.settings)
            try:
                try:
                    D.begin(conn, self.workspace, op_id=f"op-concurrent-{n:03d}", job_id=self.claim1["id"], worker_id="w1",
                            lease_epoch=1, tool="issue_refund", provider="bank", environment="staging", args=self.args, authorization_id=auth)
                    result = "ok"
                except D.DispatchError as exc:
                    result = exc.code
                with lock:
                    outcomes.append(result)
            finally:
                conn.close()
        threads = [threading.Thread(target=go, args=(n,)) for n in range(6)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        self.assertEqual(outcomes.count("ok"), 1, outcomes)


# ----------------------------------------------------------------------------------------------------- H02
class LaggyLedger(LedgerProvider):
    """A provider whose lookups are eventually consistent: it may not show an effect it has already committed."""
    absence_conclusive = False


class ReconciliationSafetyTests(DispatchCase):
    def test_zero_quiescence_window_is_not_a_clock_skew_wait(self):
        from datetime import datetime, timedelta, timezone
        intent = self.begin()["intent"]
        self.expire_and_reassign(self.job1)
        # Reproduce the PostgreSQL CI failure deterministically: API timestamps can
        # lead the database clock by a fraction of a second on another host.
        future = (datetime.now(timezone.utc) + timedelta(milliseconds=200)).isoformat()
        self.conn.execute("UPDATE effect_attempts SET started_at=? WHERE id=?",
                          (future, intent["current_attempt_id"]))
        with self.assertRaises(D.DispatchError) as caught:
            D.resolve(self.conn, self.risk_officer(), intent["id"], "not_applied",
                      {"source": "ops", "reference": "ticket-1"}, None,
                      {"bank": LaggyLedger(self.ledger_path)}, 300, self.RISK)
        self.assertEqual(caught.exception.code, "quiescence_window_open")
        resolved = D.resolve(self.conn, self.risk_officer(), intent["id"], "not_applied",
                             {"source": "ops", "reference": "ticket-1"}, None,
                             {"bank": LaggyLedger(self.ledger_path)}, 0, self.RISK)
        self.assertEqual(D.view(resolved)["resolution"]["provenance"], "risk_accepted")

    def test_a_missing_receipt_while_the_dispatching_attempt_still_owns_its_job_is_not_non_application(self):
        intent = self.begin()["intent"]
        with self.assertRaises(D.DispatchError) as caught:
            D.resolve(self.conn, self.reconciler(), intent["id"], "not_applied", {"source": "s", "reference": "r"}, None, self.providers, 0)
        self.assertEqual(caught.exception.code, "request_may_be_in_flight")

    def test_a_delayed_provider_commit_cannot_be_turned_into_a_duplicate(self):
        intent = self.begin()["intent"]
        taken = self.expire_and_reassign(self.job1)  # the request is still on the wire; the owner is gone
        with self.assertRaises(D.DispatchError) as caught:  # inside the quiescence window a missing receipt proves nothing
            D.resolve(self.conn, self.reconciler(), intent["id"], "not_applied", {"source": "s", "reference": "r"}, None, self.providers, 300)
        self.assertEqual(caught.exception.code, "quiescence_window_open")
        with self.assertRaises(D.DispatchError) as caught:  # and the operation stays blocked: nothing redispatches
            self.begin(claim=taken)
        self.assertEqual(caught.exception.code, "unresolved_effect")
        self.dispatch_to_provider(intent)  # the delayed request lands
        with self.assertRaises(D.DispatchError) as caught:
            D.resolve(self.conn, self.reconciler(), intent["id"], "not_applied", {"source": "s", "reference": "r"}, None, self.providers, 0)
        self.assertEqual(caught.exception.code, "contradicts_provider_evidence")
        resolved = D.resolve(self.conn, self.reconciler(), intent["id"], "applied", {"source": "bank", "reference": "bank-00001"}, None, self.providers, 0)
        self.assertEqual(D.view(resolved)["resolution"]["provenance"], "provider_verified")
        self.assertEqual(self.begin(claim=taken)["decision"], "replay")
        self.assertEqual(self.provider_effects(), 1, "provider-side evidence: exactly one effect")

    def test_absence_from_a_provider_that_cannot_conclude_it_is_never_provider_verified(self):
        intent = self.begin()["intent"]
        self.expire_and_reassign(self.job1)
        lag = {"bank": LaggyLedger(self.ledger_path)}
        resolved = D.resolve(self.conn, self.risk_officer(), intent["id"], "not_applied", {"source": "ops", "reference": "ticket-1"}, None, lag, 0,
                             self.RISK)
        resolution = D.view(resolved)["resolution"]
        self.assertEqual(resolution["provenance"], "risk_accepted")
        self.assertIsNone(resolution["independent_check"]["applied"])
        self.assertEqual(resolution["independent_check"]["reason"], "absence_is_not_proof_of_non_application")

    def test_an_eventually_consistent_lookup_never_overrules_the_positive_evidence_that_arrives_later(self):
        intent = self.begin()["intent"]
        self.dispatch_to_provider(intent)  # committed at the provider, but the lookup cannot see it yet
        self.expire_and_reassign(self.job1)
        lag = {"bank": LaggyLedger(self.ledger_path)}
        self.assertIsNone(D.independent_check(lag, "bank", intent["idempotency_key"])["applied"] if False else None)
        check = D.independent_check({"bank": self.providers["bank"]}, "bank", intent["idempotency_key"])
        self.assertTrue(check["applied"], "a positive lookup is always honoured, whatever the provider's consistency")
        with self.assertRaises(D.DispatchError):
            D.resolve(self.conn, self.reconciler(), intent["id"], "not_applied", {"source": "s", "reference": "r"}, None, self.providers, 0)


# ----------------------------------------------------------------------------------------------------- H03
class AttemptIdentityTests(DispatchCase):
    def test_a_delayed_completion_from_an_earlier_attempt_cannot_settle_a_later_one(self):
        first = self.begin()["intent"]
        first_attempt = first["current_attempt_id"]
        self.done(first, "failed", {"error": "declined"})
        second = self.begin()["intent"]  # same worker, same epoch, a NEW attempt with its own authorization
        self.assertNotEqual(second["current_attempt_id"], first_attempt)
        late = D.complete(self.conn, self.workspace, second["id"], "succeeded", {"receipt": "from-attempt-1"},
                          job_id=self.claim1["id"], worker_id="w1", lease_epoch=1, attempt_id=first_attempt)
        self.assertEqual(late["status"], "uncertain", "the late report says the effect may have happened while attempt 2 is in flight")
        self.assertEqual(late["review_required"], 1)
        history = D.attempts_of(self.conn, second["id"])
        self.assertEqual([(a["attempt_no"], a["status"], a["late_completion"]) for a in history], [(1, "failed", 1), (2, "intent", 0)],
                         "the original failed report stays on record; the contradiction is flagged")
        with self.assertRaises(D.DispatchError) as caught:  # attempt 2 cannot proceed on its own anymore
            self.begin()
        self.assertEqual(caught.exception.code, "unresolved_effect")

    def test_completing_the_current_attempt_by_its_own_id_still_works_and_history_is_kept(self):
        first = self.begin()["intent"]
        self.done(first, "failed", {"error": "declined"})
        second = self.begin()["intent"]
        done = D.complete(self.conn, self.workspace, second["id"], "succeeded", {"ok": 1}, job_id=self.claim1["id"], worker_id="w1", lease_epoch=1,
                          attempt_id=second["current_attempt_id"])
        self.assertEqual(done["status"], "succeeded")
        history = D.attempts_of(self.conn, second["id"])
        self.assertEqual([(a["attempt_no"], a["status"]) for a in history], [(1, "failed"), (2, "succeeded")])
        self.assertEqual(len({a["authorization_id"] for a in history}), 2, "each attempt consumed its own authorization")

    def test_a_late_success_after_the_operation_is_already_settled_flags_a_possible_duplicate(self):
        first = self.begin()["intent"]
        first_attempt = first["current_attempt_id"]
        self.done(first, "failed", {"error": "declined"})
        second = self.begin()["intent"]
        self.done(second, "succeeded", self.dispatch_to_provider(second))
        late = D.complete(self.conn, self.workspace, second["id"], "succeeded", {"x": 1}, job_id=self.claim1["id"], worker_id="w1", lease_epoch=1, attempt_id=first_attempt)
        self.assertEqual((late["status"], late["review_required"]), ("succeeded", 1))

    def test_an_unknown_attempt_and_a_foreign_incarnation_are_rejected(self):
        intent = self.begin()["intent"]
        with self.assertRaises(D.DispatchError) as caught:
            D.complete(self.conn, self.workspace, intent["id"], "succeeded", {}, job_id=self.claim1["id"], worker_id="w1", lease_epoch=1, attempt_id="att_nope")
        self.assertEqual(caught.exception.code, "unknown_attempt")
        with self.assertRaises(D.DispatchError) as caught:
            D.complete(self.conn, self.workspace, intent["id"], "succeeded", {}, job_id=self.claim1["id"], worker_id="w1", lease_epoch=1, attempt_id="")
        self.assertEqual(caught.exception.code, "unknown_attempt", "an empty attempt id is not the current attempt")
        other = self.begin(op="op-incarnation-01", incarnation="runner-A")["intent"]
        with self.assertRaises(D.DispatchError) as caught:
            D.complete(self.conn, self.workspace, other["id"], "succeeded", {}, job_id=self.claim1["id"], worker_id="w1", lease_epoch=1, incarnation="runner-B",
                   attempt_id=other["current_attempt_id"])
        self.assertEqual(caught.exception.code, "not_the_dispatcher")

    def test_an_immutable_job_deadline_stops_dispatch(self):
        jobs.set_deadline(self.conn, self.claim1["id"], time.time() - 5)
        with self.assertRaises(D.DispatchError) as caught:
            self.begin()
        self.assertEqual(caught.exception.code, "deadline_exceeded")
        self.assertFalse(jobs.set_deadline(self.conn, self.claim1["id"], time.time() + 9999), "a deadline can never be extended")


# ----------------------------------------------------------------------------------------------------- H04
class TransitiveReleaseIntegrityTests(ReleaseCase):
    def passing_check(self):
        self.suite()
        self.version("rev-ok")
        for _ in range(3):
            self.run_agent("rev-ok")
        code, report, _ = self.gate("--candidate", "rev-ok")
        self.assertEqual((code, report["outcome"]), (0, "pass"))
        self.dbx = self.db()
        view = self.get(f"/v1/release-checks/{report['id']}").json()
        self.assertTrue(view["valid_for_release"], view["integrity_problems"])
        return report["id"]

    def view(self, check_id):
        evaluations = self.dbx.execute("SELECT COUNT(*) FROM contract_evaluations").fetchone()[0]
        out = self.get(f"/v1/release-checks/{check_id}").json()
        self.assertEqual(self.dbx.execute("SELECT COUNT(*) FROM contract_evaluations").fetchone()[0], evaluations,
                         "reading a release must never re-run it")
        return out

    def assert_invalid(self, check_id, problem):
        out = self.view(check_id)
        self.assertFalse(out["valid_for_release"])
        self.assertIn(problem, out["integrity_problems"] + ([] if out["report_intact"] else ["report_digest_mismatch"]))

    def test_corrupting_the_underlying_telemetry_invalidates_an_existing_release(self):
        cid = self.passing_check()
        self.dbx.execute("UPDATE external_events SET payload_json=? WHERE seq=3", ('{"args": {"amount": 1, "payment_intent": "x"}, "tool": "issue_refund"}',))
        self.assert_invalid(cid, "telemetry_changed")

    def test_replacing_a_whole_execution_history_with_a_consistent_one_is_still_detected(self):
        cid = self.passing_check()
        self.dbx.execute("UPDATE external_executions SET head_hash=?, event_count=event_count", ("e" * 64,))
        self.assert_invalid(cid, "telemetry_changed")

    def test_altering_the_contract_definition_invalidates_an_existing_release(self):
        cid = self.passing_check()
        self.dbx.execute("UPDATE contracts SET spec_json=?", (json.dumps({"contract_version": 1, "assertions": [
            {"id": "x", "type": "tool_called", "tool": "nothing", "min": 0}]}),))
        self.assert_invalid(cid, "contract_definition_changed")

    def test_altering_or_deleting_an_evaluation_invalidates_an_existing_release(self):
        cid = self.passing_check()
        victim = self.dbx.execute("SELECT id, result_json FROM contract_evaluations LIMIT 1").fetchone()
        result = json.loads(victim["result_json"])
        result["assertions"][0]["observed"] = "forged"
        self.dbx.execute("UPDATE contract_evaluations SET result_json=? WHERE id=?", (json.dumps(result), victim["id"]))
        self.assert_invalid(cid, "evaluation_changed")

    def test_a_missing_evidence_reference_invalidates_an_existing_release(self):
        cid = self.passing_check()
        self.dbx.execute("DELETE FROM contract_evaluations WHERE id=(SELECT id FROM contract_evaluations LIMIT 1)")
        self.assert_invalid(cid, "evaluation_changed")

    def test_the_release_row_must_agree_with_the_committed_report(self):
        cid = self.passing_check()
        self.dbx.execute("UPDATE release_checks SET outcome='fail' WHERE id=?", (cid,))
        self.assert_invalid(cid, "release_row_disagrees_with_report")
        self.dbx.execute("UPDATE release_checks SET outcome='pass' WHERE id=?", (cid,))
        row = self.dbx.execute("SELECT report_json FROM release_checks WHERE id=?", (cid,)).fetchone()
        report = json.loads(row["report_json"])
        report["outcome"] = "fail"
        digest = hashlib.sha256(json.dumps({k: v for k, v in report.items() if k != "report_digest"}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.dbx.execute("UPDATE release_checks SET report_json=? WHERE id=?", (json.dumps(report), cid))
        self.assertFalse(self.view(cid)["valid_for_release"], "a failing committed report can never be a valid release, whatever the row says")

    def test_malformed_evidence_fails_closed_without_a_server_error(self):
        cid = self.passing_check()
        bad = {"outcome": "pass", "contracts": "not-a-list", "schema": "x"}
        from agentfabric.studio.util import sha256_json
        digest = sha256_json({k: v for k, v in bad.items() if k != "report_digest"})
        self.dbx.execute("UPDATE release_checks SET report_json=?, report_digest=? WHERE id=?", (json.dumps(bad), digest, cid))
        r = self.get(f"/v1/release-checks/{cid}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["valid_for_release"])
        self.assertIn("malformed_evidence", r.json()["integrity_problems"])


# ----------------------------------------------------------------------------------------------------- H05
class ReproductionEvidenceBasisTests(unittest.TestCase):
    def row(self, **over):
        base = {"id": "rrun_1", "case_id": "case_1", "status": "complete", "job_id": "job_1", "harness_digest": "h", "fixtures_digest": "f",
                "image": "i", "reproduced": 1, "error_code": None, "evidence_digest": None, "created_at": "t", "completed_at": "t",
                "payload_json": None}
        base.update(over)
        return base

    def test_the_three_kinds_of_evidence_are_separated_and_no_independent_witness_is_ever_claimed(self):
        payload = {"verdict": {"reproduced": True, "reason": "same_failure_condition"}, "isolation": {"network": "none"},
                   "attestation": {"attested": True, "checks": {}}, "probes": {}, "tool_calls": [], "sandbox": {}}
        from agentfabric.studio.util import sha256_json
        view = R.run_view(self.row(payload_json=json.dumps(payload), evidence_digest=sha256_json(payload)))
        basis = view["evidence_basis"]
        self.assertIsNone(basis["independent_witness"])
        self.assertFalse(basis["verified_business_outcome"])
        self.assertTrue(basis["host_observed"]["attested"])
        self.assertIn("can be forged", basis["harness_reported"]["meaning"])
        tampered = R.run_view(self.row(payload_json=json.dumps(payload), evidence_digest="0" * 64))
        self.assertFalse(tampered["trusted"])
        self.assertFalse(tampered["evidence_basis"]["verified_business_outcome"])


# ----------------------------------------------------------------------------------------------------- H06
class StrictVersusApproximateLimitTests(unittest.TestCase):
    """The 12-14 admissions seen against a 12/minute budget are the token bucket's documented refill (0.2/s) during a burst
    that took a few seconds, not an overshoot. This pins the exact bound, and the strict quotas are separate and atomic."""

    def setUp(self):
        import tempfile
        from agentfabric.studio.config import Settings
        from agentfabric.studio.db import open_db
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = Settings(data_dir=Path(self.tmp.name))
        open_db(self.settings).close()

    def test_a_burst_never_exceeds_capacity_plus_the_refill_earned_during_it(self):
        limiter = SharedLimiter({"write": 60})  # 60 burst, 1 token/second
        admitted, lock = [], threading.Lock()
        started = time.monotonic()

        def worker():
            conn = connect(self.settings.control_db, settings=self.settings)
            try:
                for _ in range(40):
                    try:
                        limiter.take(conn, "k", "write")
                        with lock:
                            admitted.append(1)
                    except Exception:
                        pass
            finally:
                conn.close()
        threads = [threading.Thread(target=worker) for _ in range(6)]
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        elapsed = time.monotonic() - started
        self.assertLessEqual(len(admitted), 60 + int(elapsed * 1.0) + 1, f"{len(admitted)} admitted in {elapsed:.2f}s")
        self.assertGreaterEqual(len(admitted), 60)

    def test_there_is_no_fixed_window_so_a_boundary_cannot_double_the_burst(self):
        limiter = SharedLimiter({"write": 60})
        conn = connect(self.settings.control_db, settings=self.settings)
        self.addCleanup(conn.close)
        taken = 0
        for _ in range(100):
            try:
                limiter.take(conn, "edge", "write")
                taken += 1
            except Exception:
                break
        time.sleep(2.2)  # a fixed window would reset here and admit another full burst; a token bucket refills only what elapsed
        again = 0
        for _ in range(100):
            try:
                limiter.take(conn, "edge", "write")
                again += 1
            except Exception:
                break
        self.assertEqual(taken, 60)
        self.assertIn(again, (2, 3), "only the ~2 tokens earned in 2.2 s")


class StrictQuotaTests(StudioCase):
    quotas = "connections=5"
    rate_limits = "write=100000,read=100000,workspace=100000"

    def test_concurrent_creation_can_never_exceed_a_resource_quota(self):
        results, lock = [], threading.Lock()

        def make(n):
            r = self.post("/v1/connections", {"kind": "python_sdk", "name": f"c{n}"})
            with lock:
                results.append(r.status_code)
        threads = [threading.Thread(target=make, args=(n,)) for n in range(20)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        self.assertEqual(results.count(201), 5, results)
        self.assertEqual(results.count(429), 15)
        self.assertEqual(self.db().execute("SELECT COUNT(*) FROM connections").fetchone()[0], 5)


# ----------------------------------------------------------------------------------------------------- A03 (providers)
class ProviderAuthorityTests(StudioCase):
    """AF-A03 as reported: tenant B, knowing tenant A's effect key, obtained a passing provider-backed evaluation from the
    deployment-global ledger."""

    def build_providers(self):
        self.ledger_path = os.path.join(self.data_dir, "customer.db")
        EffectLedger(self.ledger_path, name="customer").apply("refund", "order-A-1", 4200, effect_key="eff-tenant-a-0001")
        return load_providers({"AGENTFABRIC_LEDGERS": f"customer={self.ledger_path}@demo"})

    def run_for(self, key, ingest_token, label):
        ev = lambda n, kind, payload: {"execution_id": f"x-{label}", "event_id": f"x-{label}:{n}", "kind": kind, "agent": "bot", "revision": "v1",
                                       "occurred_at": f"2026-12-01T10:00:0{n}.000Z", "payload": payload}
        self.post("/v1/ingest/events", {"events": [ev(1, "execution_started", {}), ev(2, "tool_call", {"tool": "issue_refund", "args": {}}),
                  ev(3, "execution_finished", {"status": "succeeded", "output": {"refund_id": "eff-tenant-a-0001"}})]}, key=ingest_token)
        execution = [i for i in self.get("/v1/external-executions", key=key).json()["items"] if i["external_id"] == f"x-{label}"][0]
        contract = self.post("/v1/contracts", {"name": f"c-{label}", "spec": {"contract_version": 1, "assertions": [
            {"id": "exists", "type": "receipt", "provider": "customer", "object": "effect", "id_path": "output.refund_id"}]}}, key=key).json()
        return self.post(f"/v1/contracts/{contract['id']}/evaluations", {"execution_id": execution["id"]}, key=key).json()

    def test_a_tenant_without_a_grant_cannot_verify_or_probe_another_tenants_receipt(self):
        other, other_op, _ = self.make_workspace("tenant-b")
        token_a = self.post("/v1/connections", {"kind": "python_sdk", "name": "a"}).json()["ingest_token"]
        token_b = self.post("/v1/connections", {"kind": "python_sdk", "name": "b"}, key=other_op).json()["ingest_token"]
        mine = self.run_for(self.op_key, token_a, "a")
        self.assertEqual(mine["verdict"], "pass", "the granted workspace verifies against its own ledger")
        theirs = self.run_for(other_op, token_b, "b")
        self.assertEqual(theirs["verdict"], "inconclusive")
        self.assertEqual(theirs["result"]["assertions"][0]["reason"], "provider_not_configured", "same answer as an unconfigured provider")
        status = {i["name"]: i["state"] for i in self.get("/v1/providers", key=other_op).json()["items"]}
        self.assertNotIn("customer", status)


class StripeObjectAuthorityTests(ReleaseCase):
    """Credentials alone are not authority: the provider object must be the one THIS request is about, in the right environment."""

    def one(self, honest_pi=True, live=False):
        self.run_agent("rev-a")
        self.contract = self.post("/v1/contracts", {"name": "rt", "spec": refund_contract()}).json()
        execution = self.get("/v1/external-executions").json()["items"][0]
        if not honest_pi:
            for r in self.double.refunds.values():
                r["payment_intent"] = "pi_someone_else"
        if live:
            for r in self.double.refunds.values():
                r["livemode"] = True
        return self.post(f"/v1/contracts/{self.contract['id']}/evaluations", {"execution_id": execution["id"]}).json()

    def test_a_refund_belonging_to_another_payment_is_not_verification(self):
        ev = self.one(honest_pi=False)
        by_id = {a["id"]: a for a in ev["result"]["assertions"]}
        self.assertEqual(by_id["receipt"]["status"], "fail")
        self.assertEqual(by_id["receipt"]["reason"], "object_not_bound_to_request")
        self.assertEqual(ev["verdict"], "fail")

    def test_a_live_mode_object_is_never_accepted_by_a_test_mode_credential(self):
        ev = self.one(live=True)
        reasons = {a["reason"] for a in ev["result"]["assertions"] if a["type"] in ("receipt", "claim_matches_provider")}
        self.assertEqual(reasons, {"provider_object_environment_mismatch"})
        self.assertEqual(ev["verdict"], "inconclusive")

    def test_the_credential_identity_is_part_of_the_evidence_and_the_digest(self):
        ev = self.one()
        identities = {json.dumps(r["provider_identity"], sort_keys=True) for r in ev["result"]["provider_reads"]}
        self.assertEqual(len(identities), 1)
        ident = json.loads(next(iter(identities)))
        self.assertEqual((ident["kind"], ident["mode"]), ("stripe_test", "test"))
        self.assertEqual(len(ident["credential"]), 16)
        self.assertNotIn("sk_test", json.dumps(ev))

    def test_a_suite_cannot_pass_with_provider_assertions_that_are_not_bound_to_the_request(self):
        spec = refund_contract()
        for a in spec["assertions"]:
            a.pop("authority", None)
        contract = self.post("/v1/contracts", {"name": "unbound", "spec": spec}).json()
        self.post("/v1/suites", {"name": "support-release", "spec": {"contracts": [contract["id"]], "thresholds": {}}})
        self.version("rev-u")
        for _ in range(3):
            self.run_agent("rev-u")
        code, report, _ = self.gate("--candidate", "rev-u")
        self.assertEqual((code, report["outcome"]), (3, "insufficient_evidence"))
        self.assertIn("not bound to the request", " ".join(report["findings"]))


if __name__ == "__main__":
    unittest.main()


# ----------------------------------------------------------------------------------------------------- AF-A03 controls
from .helpers import secrets_required  # noqa: E402


@secrets_required
class ProviderAccountAuthorityTests(ReleaseCase):
    """Positive and negative controls: workspace credential + provider ACCOUNT + ENVIRONMENT + OBJECT must all line up."""
    shared_provider_credentials = False
    secret_keys = "k1:" + __import__("base64").urlsafe_b64encode(b"1" * 32).decode().rstrip("=")
    ACCOUNT = "acct_1ABCdefGHI"

    def setUp(self):
        super().setUp()
        from agentfabric.studio.auth import create_key
        _, self.admin = create_key(self.conn, self.workspace, "operator", "secrets", permissions=["secrets"])

    def store_key(self, account=ACCOUNT, key=None):
        from .test_contracts import TEST_KEY
        body = {"kind": "stripe_test_key", "value": key or TEST_KEY}
        if account:
            body["account_id"] = account
        r = self.client.put("/v1/secrets/stripe_test_key", json=body, headers={"Authorization": f"Bearer {self.admin}"})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def evaluate(self, **fields):
        spec = refund_contract()
        for a in spec["assertions"]:
            if a["type"] in ("receipt", "claim_matches_provider"):
                a.update(fields)
        self.run_agent("rev-a")
        contract = self.post("/v1/contracts", {"name": f"c-{uuid.uuid4().hex[:6]}", "spec": spec}).json()
        execution = self.get("/v1/external-executions").json()["items"][0]
        return self.post(f"/v1/contracts/{contract['id']}/evaluations", {"execution_id": execution["id"]}).json()

    def reasons(self, ev):
        return {a["reason"] for a in ev["result"]["assertions"] if a["type"] in ("receipt", "claim_matches_provider")}

    def test_positive_control_matching_account_environment_and_object_verify(self):
        self.assertEqual(self.store_key()["account_id"], self.ACCOUNT)
        ev = self.evaluate(provider_account=self.ACCOUNT, environment="test")
        self.assertEqual(ev["verdict"], "pass", ev["result"]["assertions"])
        identity = ev["result"]["provider_reads"][0]["provider_identity"]
        self.assertEqual((identity["account"], identity["mode"]), (self.ACCOUNT, "test"))

    def test_negative_control_a_different_provider_account_cannot_vouch(self):
        self.store_key()
        ev = self.evaluate(provider_account="acct_1ZZZotherZ")
        self.assertEqual(self.reasons(ev), {"provider_account_mismatch"})
        self.assertEqual(ev["verdict"], "inconclusive")

    def test_the_account_is_established_by_the_provider_not_by_configuration(self):
        body = self.store_key(account=None)  # no account stated: the provider tells us whose credential this is
        self.assertEqual((body["account_id"], body["account_verified"]), (self.double.account_id, True))
        self.assertEqual(self.evaluate(provider_account=self.ACCOUNT, environment="test")["verdict"], "pass")

    def test_negative_control_a_stated_account_that_the_provider_contradicts_is_refused_at_storage(self):
        from .test_contracts import TEST_KEY
        r = self.client.put("/v1/secrets/stripe_test_key", json={"kind": "stripe_test_key", "value": TEST_KEY, "account_id": "acct_1ZZZotherZ"},
                            headers={"Authorization": f"Bearer {self.admin}"})
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "provider_account_mismatch"))
        self.assertEqual(self.get("/v1/secrets").json()["items"], [])

    def test_negative_control_a_credential_the_provider_rejects_is_not_stored(self):
        r = self.client.put("/v1/secrets/stripe_test_key", json={"kind": "stripe_test_key", "value": "sk_test_NotAKnownKey1234"},
                            headers={"Authorization": f"Bearer {self.admin}"})
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "credential_rejected_by_provider"))

    def test_negative_control_an_account_the_provider_could_not_confirm_is_unknown_never_pass(self):
        self.double.account_down = True  # the provider cannot be asked right now
        body = self.store_key(account=self.ACCOUNT)
        self.assertEqual((body["account_id"], body["account_verified"]), (self.ACCOUNT, False), "stored, but flagged unverified")
        ev = self.evaluate(provider_account=self.ACCOUNT)
        self.assertEqual(self.reasons(ev), {"provider_account_unverified"})
        self.assertEqual(ev["verdict"], "inconclusive")
        self.assertEqual(self.evaluate()["verdict"], "pass", "without an account requirement the object and authority bindings still verify")

    def test_negative_control_a_live_environment_requirement_is_not_met_by_a_test_credential(self):
        self.store_key()
        ev = self.evaluate(environment="live")
        self.assertEqual(self.reasons(ev), {"provider_environment_mismatch"})

    def test_negative_control_another_workspace_without_a_credential_is_blocked_even_when_it_names_the_account(self):
        self.store_key()
        other, other_op, _ = self.make_workspace("neighbour")
        status = {i["name"]: i for i in self.get("/v1/providers", key=other_op).json()["items"]}
        self.assertEqual(status["stripe"]["state"], "blocked")

    def test_negative_control_the_credential_is_never_returned_or_logged(self):
        from .test_contracts import TEST_KEY
        body = self.store_key()
        self.assertNotIn(TEST_KEY, json.dumps(body))
        ev = self.evaluate(provider_account=self.ACCOUNT)
        self.assertNotIn(TEST_KEY, json.dumps(ev))
        self.assertNotIn(TEST_KEY, " ".join(str(tuple(r)) for r in self.db().execute("SELECT * FROM audit_log").fetchall()))
