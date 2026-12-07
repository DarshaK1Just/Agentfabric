"""M3a: lease ownership enforced at the mediated dispatch boundary, not only at the final database write.

Every claim below is checked against PROVIDER-SIDE evidence (the independent payments ledger file and the call log),
never against the runtime's own report. Nothing here asserts that a dispatched effect can be undone: it cannot.
"""
import json
import sqlite3
import threading
import unittest
import uuid
from contextlib import closing

from .helpers import CANDIDATE, StudioCase, has_module, studio_required

if has_module("fastapi"):
    from agentfabric.studio import jobs, runner
    from agentfabric.studio.db import connect
    from agentfabric.studio.providers import CallLog, EffectLedger
    from agentfabric.studio.scenarios import P, Spec, read_jsonl, run_governed


@studio_required
class DispatchFenceTests(StudioCase):
    def setUp(self):
        super().setUp()
        job, _ = jobs.submit(self.conn, self.workspace, "scenario_run", {"n": 1}, "fence-" + uuid.uuid4().hex)
        self.job_id = job["id"]
        self.claim = jobs.claim(self.conn, "w1", 30)
        self.assertEqual(self.claim["id"], self.job_id)
        self.row = runner.start_run(self.conn, self.settings, run_id="run_" + self.job_id[4:], workspace_id=self.workspace,
                                    job_id=self.job_id, scenario_id="refund", role="candidate", revision=CANDIDATE)
        self.spec = runner.ev.spec_from_row(self.conn, self.row)
        self.spec.run_dir.mkdir(parents=True, exist_ok=True)  # what execute() does before running

    def own_connection(self):
        conn = connect(self.settings.control_db, settings=self.settings)
        self.addCleanup(conn.close)
        return conn

    def fence_for(self, worker, epoch, conn=None):
        conn = conn or self.own_connection()
        return lambda step, tool: jobs.assert_owner(conn, self.job_id, worker, epoch)

    def refunds(self):
        if not P(self.spec.run_dir).payments.exists():
            return 0
        with closing(sqlite3.connect(P(self.spec.run_dir).payments)) as db:
            return db.execute("SELECT COUNT(*) FROM effects WHERE operation='refund'").fetchone()[0]

    def dispatched_tools(self):
        return [c["tool"] for c in CallLog(P(self.spec.run_dir).calls).read()]

    def test_a_refused_dispatch_reaches_no_provider_and_leaves_the_step_uncertain_not_redispatchable(self):
        def fence(step, tool):
            if tool == "issue_refund":  # ownership "lost" exactly at the effect boundary
                raise jobs.DispatchRefused(self.job_id)
        with self.assertRaises(jobs.DispatchRefused):
            run_governed(self.spec, "single", fence)
        self.assertEqual(self.refunds(), 0, "provider ledger: the refused dispatch must not have reached the provider")
        self.assertNotIn("issue_refund", self.dispatched_tools())

        # A new owner resumes. The journal holds an effect INTENT with no outcome, which is ambiguous by definition.
        status = run_governed(self.spec, "recover")
        self.assertEqual(status, "uncertain")
        self.assertEqual(self.refunds(), 0, "an ambiguous step is never re-dispatched without positive evidence")
        events = {e["kind"] for e in read_jsonl(P(self.spec.run_dir).harness)}
        self.assertIn("redispatch_blocked", events)
        self.assertNotIn("redispatch_leaked", events)

    def test_a_dispatch_already_in_flight_completes_is_recorded_and_the_stale_owner_dispatches_nothing_more(self):
        committed, proceed = threading.Event(), threading.Event()
        original = EffectLedger.apply
        outcome = {}

        def slow_apply(ledger, operation, *args, **kwargs):
            receipt = original(ledger, operation, *args, **kwargs)  # the provider has now committed the effect
            if operation == "refund":
                committed.set()
                proceed.wait(20)  # ...and the worker learns nothing until later
            return receipt

        def stale_worker():
            try:
                run_governed(self.spec, "single", self.fence_for("w1", self.claim["lease_epoch"]))
                outcome["result"] = "completed"
            except jobs.DispatchRefused:
                outcome["result"] = "refused"
            except BaseException as exc:  # pragma: no cover
                outcome["result"] = repr(exc)

        EffectLedger.apply = slow_apply
        self.addCleanup(setattr, EffectLedger, "apply", original)
        thread = threading.Thread(target=stale_worker)
        thread.start()
        self.assertTrue(committed.wait(20), "the refund was never dispatched")

        # While the request is in flight the lease is lost and the job is handed to another worker.
        self.conn.execute("UPDATE jobs SET status='queued', lease_owner=NULL WHERE id=?", (self.job_id,))
        taken = jobs.claim(self.conn, "w2", 30)
        self.assertEqual((taken["id"], taken["lease_epoch"]), (self.job_id, self.claim["lease_epoch"] + 1))
        proceed.set()
        thread.join(30)

        self.assertEqual(outcome["result"], "refused", "the stale owner must stop at its next dispatch")
        self.assertEqual(self.refunds(), 1, "the in-flight effect stands: fencing cannot, and does not claim to, undo it")
        self.assertNotIn("notify_customer", self.dispatched_tools(), "no dispatch after ownership was lost")

        status = run_governed(self.spec, "recover", self.fence_for("w2", taken["lease_epoch"]))  # the new owner resumes from the journal
        self.assertEqual(status, "succeeded")
        self.assertEqual(self.refunds(), 1, "exactly one refund overall, confirmed by the provider's own ledger")
        self.assertEqual(self.dispatched_tools().count("notify_customer"), 1)

        with self.assertRaises(jobs.StaleLease):  # and the stale owner cannot record an outcome either
            jobs.finish_ok(self.conn, self.job_id, "w1", self.claim["lease_epoch"], {"from": "stale"})
        with self.assertRaises(jobs.DispatchRefused):
            self.fence_for("w1", self.claim["lease_epoch"])("any", "any")

    def test_the_fence_also_refuses_when_the_lease_merely_expired(self):
        import time
        self.conn.execute("UPDATE jobs SET lease_expires_ts=1 WHERE id=?", (self.job_id,))
        with self.assertRaises(jobs.DispatchRefused):
            run_governed(self.spec, "single", self.fence_for("w1", self.claim["lease_epoch"]))
        self.assertEqual(self.refunds(), 0)

    def test_a_lease_the_process_already_knows_is_lost_is_refused_without_asking_the_database(self):
        jobs._LOST.add(self.job_id)
        self.addCleanup(jobs._LOST.discard, self.job_id)
        with self.assertRaises(jobs.DispatchRefused):
            jobs.assert_owner(None, self.job_id, "w1", 1)  # conn=None proves no query was made


if __name__ == "__main__":
    unittest.main()
