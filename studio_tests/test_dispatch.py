"""M3 §1: the mediated effect-dispatch contract, checked against a PROVIDER-SIDE ledger that applies every call it receives
(no idempotency at all), so any duplicate dispatch shows up as an extra row in the provider's own file."""
import sqlite3
import threading
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path

from .helpers import StudioCase, has_module, studio_required
from .test_governance import POLICY

if has_module("fastapi"):
    from agentfabric.studio import actions, dispatch as D, jobs
    from agentfabric.studio.auth import Principal, create_key
    from agentfabric.studio.db import connect
    from agentfabric.studio.provider_adapters import LedgerProvider
    from agentfabric.studio.providers import EffectLedger


@studio_required
class DispatchCase(StudioCase):
    lease_seconds = 30.0

    def setUp(self):
        super().setUp()
        self.ledger_path = Path(self.data_dir) / "provider.db"
        self.ledger = EffectLedger(self.ledger_path, name="bank")  # applies EVERY call; no idempotency support
        self.providers = {"bank": LedgerProvider(self.ledger_path)}
        self.policy, _ = actions.register_policy(self.conn, self.workspace, "p", POLICY)
        self.agent = Principal(self.workspace, "key_agent_test", "operator", frozenset())
        self.args = {"order_id": "A-100", "amount": 1200}
        self.job1, self.claim1 = self.new_job("w1")

    # -- helpers
    def new_job(self, worker, lease=30):
        job, _ = jobs.submit(self.conn, self.workspace, "scenario_run", {"n": uuid.uuid4().hex}, "d-" + uuid.uuid4().hex)
        claim = jobs.claim(self.conn, worker, lease)
        self.assertEqual(claim["id"], job["id"])
        return job, claim

    def authorize(self, args=None, workspace=None, tool="issue_refund", environment="staging", job_id=None, provider="bank"):
        """An authorization requested FOR a job and a provider, as a dispatch needs (an unbound one is refused)."""
        ws = workspace or self.workspace
        policy = self.policy if ws == self.workspace else actions.register_policy(self.conn, ws, "p", POLICY)[0]
        principal = Principal(ws, "key_agent_test", "operator", frozenset())
        row, _ = actions.create_request(self.conn, principal, policy, tool, environment, args or self.args,
                                        job_id or self.job1["id"], uuid.uuid4().hex, provider)
        self.assertEqual(row["status"], "allowed")
        return row["id"]

    def begin(self, claim=None, op="op-refund-A100", args=None, authorization=None, **over):
        claim = claim or self.claim1
        fields = dict(op_id=op, job_id=claim["id"], worker_id=claim["lease_owner"], lease_epoch=claim["lease_epoch"],
                      tool="issue_refund", provider="bank", environment="staging", args=args or self.args,
                      authorization_id=authorization or self.authorize(args, job_id=claim["id"]))
        fields.update(over)
        return D.begin(self.conn, self.workspace, **fields)

    def dispatch_to_provider(self, intent, lose=False):
        return self.ledger.apply("refund", self.args["order_id"], self.args["amount"], effect_key=intent["idempotency_key"],
                                 lose_response=lose)

    def provider_effects(self):
        with closing(sqlite3.connect(self.ledger_path)) as db:
            return db.execute("SELECT COUNT(*) FROM effects").fetchone()[0]

    def done(self, intent, outcome="succeeded", receipt=None, claim=None):
        claim = claim or self.claim1
        return D.complete(self.conn, self.workspace, intent["id"], outcome, receipt, job_id=self.claim1["id"], worker_id=claim["lease_owner"],
                          lease_epoch=claim["lease_epoch"], attempt_id=intent["current_attempt_id"])

    def expire_and_reassign(self, job, new_worker="w2"):
        self.conn.execute("UPDATE jobs SET lease_expires_ts=1 WHERE id=?", (job["id"],))
        taken = jobs.claim(self.conn, new_worker, 30)
        self.assertEqual((taken["id"], taken["lease_epoch"]), (job["id"], 2))
        return taken

    def reconciler(self):
        return Principal(self.workspace, "key_reconciler", "operator", frozenset({"reconcile"}))

    def risk_officer(self):
        return Principal(self.workspace, "key_risk_officer", "operator", frozenset({"reconcile", "accept_risk"}))

    RISK = {"statement": "The provider cannot prove this request will never commit; I accept a possible duplicate.",
            "accepts": "duplicate_effect_possible"}

    def status(self, op="op-refund-A100"):
        return self.conn.execute("SELECT status FROM effect_intents WHERE op_id=?", (op,)).fetchone()[0]


class HappyPathTests(DispatchCase):
    def test_begin_dispatch_complete_commits_intent_first_and_records_the_receipt(self):
        began = self.begin()
        self.assertEqual(began["decision"], "dispatch")
        intent = began["intent"]
        self.assertEqual(self.status(), "intent", "the intent is durable BEFORE the provider is called")
        self.assertEqual(self.provider_effects(), 0)
        receipt = self.dispatch_to_provider(intent)
        done = self.done(intent, "succeeded", receipt)
        self.assertEqual((done["status"], done["stale_completion"]), ("succeeded", 0))
        self.assertEqual(self.provider_effects(), 1)
        row = self.conn.execute("SELECT * FROM effect_intents").fetchone()
        self.assertEqual(row["request_digest"], D.request_digest("issue_refund", "bank", "staging", self.args))
        self.assertEqual(row["idempotency_key"], D.idempotency_key(self.workspace, "op-refund-A100"))

    def test_asking_again_replays_the_recorded_outcome_and_never_dispatches_twice(self):
        first = self.begin()["intent"]
        self.done(first, "succeeded", self.dispatch_to_provider(first))
        again = self.begin()
        self.assertEqual(again["decision"], "replay")
        self.assertEqual(self.provider_effects(), 1)

    def test_the_authorization_is_single_use_and_consumed_atomically_with_the_intent(self):
        auth = self.authorize()
        self.begin(authorization=auth)
        self.assertEqual(actions.get(self.conn, self.workspace, auth)["status"], "consumed")
        with self.assertRaises(D.DispatchError) as caught:  # same authorization, a different logical operation
            self.begin(op="op-other-0001", authorization=auth)
        self.assertEqual(caught.exception.code, "not_authorized")

    def test_run_effect_wraps_the_whole_contract_for_python_executors(self):
        receipt, intent = D.run_effect(self.conn, self.workspace, op_id="op-wrapped-01", job={**dict(self.claim1)},
                                       tool="issue_refund", provider="bank", environment="staging", args=self.args,
                                       authorization_id=self.authorize(),
                                       call=lambda key: self.ledger.apply("refund", "A-100", 1200, effect_key=key))
        self.assertEqual(self.status("op-wrapped-01"), "succeeded")
        self.assertEqual(self.provider_effects(), 1)
        self.assertEqual(receipt["operation"], "refund")


class RefusalTests(DispatchCase):
    def test_authorization_is_bound_to_exact_arguments_tool_and_workspace(self):
        auth = self.authorize()
        with self.assertRaises(D.DispatchError) as caught:
            self.begin(args={**self.args, "amount": 1201}, authorization=auth)
        self.assertEqual(caught.exception.code, "authorization_mismatch")
        with self.assertRaises(D.DispatchError) as caught:
            self.begin(tool="delete_account", authorization=auth)
        self.assertEqual(caught.exception.code, "authorization_mismatch")
        other, _, _ = self.make_workspace("neighbour")
        foreign = self.authorize(workspace=other)
        with self.assertRaises(D.DispatchError) as caught:
            self.begin(authorization=foreign)
        self.assertEqual(caught.exception.code, "authorization_not_found")
        self.assertEqual(actions.get(self.conn, self.workspace, auth)["status"], "allowed", "a refused begin must not spend it")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM effect_intents").fetchone()[0], 0)

    def test_an_operation_id_is_bound_to_one_immutable_request(self):
        self.begin()
        with self.assertRaises(D.DispatchError) as caught:
            self.begin(args={**self.args, "amount": 4999})
        self.assertEqual(caught.exception.code, "request_mismatch")

    def test_a_job_of_another_workspace_or_a_wrong_epoch_cannot_begin(self):
        other, _, _ = self.make_workspace("neighbour")
        with self.assertRaises(jobs.StaleLease):
            D.begin(self.conn, other, op_id="op-intruder-1", job_id=self.claim1["id"], worker_id="w1", lease_epoch=1,
                    tool="issue_refund", provider="bank", environment="staging", args=self.args,
                    authorization_id=self.authorize(workspace=other))
        with self.assertRaises(jobs.StaleLease):
            self.begin(lease_epoch=7)
        with self.assertRaises(jobs.StaleLease):
            self.begin(worker_id="not-the-owner")

    def test_cancellation_is_honoured_at_the_boundary_and_spends_nothing(self):
        jobs.cancel(self.conn, self.workspace, self.claim1["id"])
        auth = self.authorize()
        with self.assertRaises(jobs.JobCancelled):
            self.begin(authorization=auth)
        self.assertEqual(actions.get(self.conn, self.workspace, auth)["status"], "allowed")
        self.assertEqual(self.provider_effects(), 0)

    def test_completion_is_only_accepted_from_the_attempt_that_began_the_dispatch(self):
        intent = self.begin()["intent"]
        with self.assertRaises(D.DispatchError) as caught:
            D.complete(self.conn, self.workspace, intent["id"], "succeeded", {}, job_id=self.claim1["id"], worker_id="w2", lease_epoch=2,
                       attempt_id=intent["current_attempt_id"])
        self.assertEqual(caught.exception.code, "not_the_dispatcher")
        with self.assertRaises(TypeError):  # there is no "whichever attempt is current" fallback
            D.complete(self.conn, self.workspace, intent["id"], "succeeded", {}, job_id=self.claim1["id"], worker_id="w1", lease_epoch=1)
        done = self.done(intent, "succeeded", {"r": 1})
        self.assertEqual(self.done(intent, "succeeded", {"r": 1})["id"], done["id"], "an exact retry of a lost response is accepted")
        with self.assertRaises(D.DispatchError) as caught:
            self.done(intent, "failed", {"r": 2})
        self.assertEqual(caught.exception.code, "already_completed")


class OwnershipRaceTests(DispatchCase):
    def test_lease_expiry_before_begin_commits_refuses_and_leaves_the_authorization_unspent(self):
        auth = self.authorize()  # authorization succeeded...
        self.conn.execute("UPDATE jobs SET lease_expires_ts=1 WHERE id=?", (self.claim1["id"],))  # ...then the lease lapsed
        with self.assertRaises(jobs.StaleLease):
            self.begin(authorization=auth)
        self.assertEqual(actions.get(self.conn, self.workspace, auth)["status"], "allowed", "the whole begin rolled back")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM effect_intents").fetchone()[0], 0)
        self.assertEqual(self.provider_effects(), 0)

    def test_ownership_lost_while_the_provider_call_is_in_flight_is_recorded_and_never_redispatched(self):
        intent = self.begin()["intent"]  # authorization and lease were valid when the intent committed
        taken = self.expire_and_reassign(self.job1)  # the lease lapses; another worker takes the job
        receipt = self.dispatch_to_provider(intent)  # the in-flight request lands anyway: it cannot be retracted
        done = self.done(intent, "succeeded", receipt)
        self.assertEqual((done["status"], done["stale_completion"]), ("succeeded", 1), "recorded, and flagged as stale")
        again = self.begin(claim=taken)  # the new owner asks to perform the same logical operation
        self.assertEqual(again["decision"], "replay")
        self.assertEqual(self.provider_effects(), 1, "provider-side evidence: exactly one effect")

    def test_a_dispatcher_that_dies_after_the_intent_blocks_redispatch_until_reconciled(self):
        self.begin()  # the first owner commits the intent, then dies before calling the provider
        taken = self.expire_and_reassign(self.job1)
        with self.assertRaises(D.DispatchError) as caught:
            self.begin(claim=taken)
        self.assertEqual(caught.exception.code, "unresolved_effect")
        self.assertEqual(self.provider_effects(), 0)
        intent = self.conn.execute("SELECT * FROM effect_intents").fetchone()
        evidence = {"source": "provider-console", "reference": "no such refund"}
        with self.assertRaises(D.DispatchError) as caught:  # lease gone, window passed, receipt missing: STILL not enough
            D.resolve(self.conn, self.reconciler(), intent["id"], "not_applied", evidence, "nothing at the provider", self.providers, quiescence_s=0)
        self.assertEqual(caught.exception.code, "risk_decision_required")
        with self.assertRaises(D.DispatchError) as caught:  # reconcile alone cannot accept the risk
            D.resolve(self.conn, self.reconciler(), intent["id"], "not_applied", evidence, None, self.providers, 0, self.RISK)
        self.assertEqual(caught.exception.code, "forbidden")
        self.assertEqual(self.status(), "intent")
        resolved = D.resolve(self.conn, self.risk_officer(), intent["id"], "not_applied", evidence, "nothing at the provider", self.providers,
                             quiescence_s=0, risk_acceptance=self.RISK)
        self.assertEqual(resolved["status"], "not_applied")
        resolution = D.view(resolved)["resolution"]
        self.assertEqual(resolution["provenance"], "risk_accepted")
        self.assertEqual(resolution["risk_acceptance"]["accepted_by"], "key_risk_officer")
        retry = self.begin(claim=taken)  # now, and only now, a second attempt of the SAME operation may proceed
        self.assertEqual(retry["decision"], "dispatch")
        self.assertEqual(retry["intent"]["attempts"], 2)
        self.assertEqual(retry["intent"]["idempotency_key"], intent["idempotency_key"], "same stable key for every attempt")
        self.done(retry["intent"], "succeeded", self.dispatch_to_provider(retry["intent"]), claim=taken)
        self.assertEqual(self.provider_effects(), 1)

    def test_a_lost_response_is_resolved_from_provider_evidence_and_a_contradicting_claim_is_refused(self):
        intent = self.begin()["intent"]
        with self.assertRaises(Exception):
            self.dispatch_to_provider(intent, lose=True)  # the provider committed, the response was lost
        self.done(intent, "uncertain", {"error_type": "ProviderTimeout"})
        taken = self.expire_and_reassign(self.job1)
        with self.assertRaises(D.DispatchError) as caught:
            self.begin(claim=taken)
        self.assertEqual(caught.exception.code, "unresolved_effect")
        with self.assertRaises(D.DispatchError) as caught:  # an operator claims it never happened; the ledger says otherwise
            D.resolve(self.conn, self.reconciler(), intent["id"], "not_applied", {"source": "s", "reference": "r"}, None, self.providers, quiescence_s=0)
        self.assertEqual(caught.exception.code, "contradicts_provider_evidence")
        self.assertEqual(self.status(), "uncertain")
        applied = D.resolve(self.conn, self.reconciler(), intent["id"], "applied", {"source": "bank-ledger", "reference": "bank-00001"},
                            None, self.providers)
        self.assertEqual((applied["status"], D.view(applied)["resolution"]["provenance"]), ("succeeded", "provider_verified"))
        self.assertEqual(self.begin(claim=taken)["decision"], "replay")
        self.assertEqual(self.provider_effects(), 1)

    def test_resolution_needs_the_reconcile_permission_and_never_overrides_a_recorded_outcome(self):
        intent = self.begin()["intent"]
        with self.assertRaises(D.DispatchError) as caught:
            D.resolve(self.conn, self.agent, intent["id"], "applied", {"source": "s", "reference": "r"}, None, self.providers)
        self.assertEqual(caught.exception.code, "forbidden")
        self.done(intent, "succeeded", self.dispatch_to_provider(intent))
        with self.assertRaises(D.DispatchError) as caught:
            D.resolve(self.conn, self.reconciler(), intent["id"], "not_applied", {"source": "s", "reference": "r"}, None, self.providers)
        self.assertEqual(caught.exception.code, "not_unresolved")

    def test_a_provider_that_cannot_be_queried_can_only_be_reopened_by_an_explicit_risk_decision(self):
        intent = self.begin()["intent"]
        self.expire_and_reassign(self.job1)  # the dispatching attempt is gone
        args = (intent["id"], "not_applied", {"source": "ops", "reference": "ticket-9"}, "provider has no lookup", {})
        with self.assertRaises(D.DispatchError) as caught:
            D.resolve(self.conn, self.reconciler(), *args, quiescence_s=0)
        self.assertEqual(caught.exception.code, "risk_decision_required")
        resolved = D.resolve(self.conn, self.risk_officer(), *args, quiescence_s=0, risk_acceptance=self.RISK)
        self.assertEqual(D.view(resolved)["resolution"]["provenance"], "risk_accepted")
        self.assertIsNone(D.view(resolved)["resolution"]["independent_check"]["applied"])


class ConcurrencyTests(DispatchCase):
    def test_racing_executors_for_one_logical_operation_produce_exactly_one_provider_effect(self):
        auths = [self.authorize() for _ in range(8)]
        results, lock = [], threading.Lock()

        def executor(n):
            conn = connect(self.settings.control_db, settings=self.settings)
            try:
                try:
                    receipt, _ = D.run_effect(conn, self.workspace, op_id="op-race-0001", job=dict(self.claim1), tool="issue_refund",
                                              provider="bank", environment="staging", args=self.args, authorization_id=auths[n],
                                              call=lambda key: (time.sleep(0.05), self.ledger.apply("refund", "A-100", 1200, effect_key=key))[1])
                    outcome = "dispatched-or-replayed"
                except D.DispatchError as exc:
                    outcome = exc.code
                with lock:
                    results.append(outcome)
            finally:
                conn.close()
        threads = [threading.Thread(target=executor, args=(n,)) for n in range(8)]
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        self.assertEqual(self.provider_effects(), 1, "provider-side evidence: one effect no matter how many executors raced")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM effect_intents").fetchone()[0], 1)
        spent = sum(actions.get(self.conn, self.workspace, a)["status"] == "consumed" for a in auths)
        self.assertEqual(spent, 1, "only the winner spent an authorization")
        self.assertEqual(set(results) - {"dispatched-or-replayed", "unresolved_effect"}, set())


if __name__ == "__main__":
    unittest.main()
