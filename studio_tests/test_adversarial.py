"""Adversarial checks: real processes, real SQLite files, real HTTP."""

import hashlib
import json
import sqlite3
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path

from .helpers import BASELINE, CANDIDATE, WEAK_CANDIDATE, StudioCase, SCENARIOS


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class IdempotencyTests(StudioCase):
    def test_repeated_requests_create_one_job_and_one_effect(self):
        self.start_worker()
        body = {"scenario_id": "refund", "revision": CANDIDATE, "role": "candidate"}
        first = self.post("/v1/jobs/scenario-runs", body, idem="same-key-12345")
        again = self.post("/v1/jobs/scenario-runs", body, idem="same-key-12345")
        self.assertEqual((first.status_code, again.status_code), (202, 200))
        self.assertEqual(first.json()["id"], again.json()["id"])
        self.assertTrue(again.json()["replayed"])
        self.wait_job(first.json()["id"])
        self.post("/v1/jobs/scenario-runs", body, idem="same-key-12345")  # even after completion
        jobs = self.get("/v1/jobs").json()["items"]
        self.assertEqual(len(jobs), 1)
        runs = self.get("/v1/runs").json()["items"]
        self.assertEqual(len(runs), 1)
        detail = self.get(f"/v1/runs/{runs[0]['id']}").json()
        self.assertEqual(len([r for r in detail["ledger"] if r["operation"] == "refund"]), 1)

    def test_key_reuse_with_different_body_conflicts_and_missing_key_is_rejected(self):
        self.post("/v1/jobs/scenario-runs", {"scenario_id": "refund", "revision": CANDIDATE, "role": "candidate"},
                  idem="reused-key-1234")
        clash = self.post("/v1/jobs/scenario-runs", {"scenario_id": "crash", "revision": CANDIDATE, "role": "candidate"},
                          idem="reused-key-1234")
        self.assertEqual(clash.status_code, 409)
        self.assertEqual(clash.json()["error"]["code"], "idempotency_conflict")
        no_key = self.client.post("/v1/jobs/scenario-runs", headers={"Authorization": f"Bearer {self.op_key}"},
                                  json={"scenario_id": "refund", "revision": CANDIDATE, "role": "candidate"})
        self.assertEqual(no_key.status_code, 400)
        self.assertEqual(no_key.json()["error"]["code"], "idempotency_key_required")
        self.assertEqual(len(self.get("/v1/jobs").json()["items"]), 1)

    def test_concurrent_submissions_admit_exactly_one_job(self):
        from agentfabric.studio import jobs
        request = {"scenario_id": "refund", "revision": CANDIDATE, "role": "candidate"}
        created, errors = [], []

        def submit():
            conn = self.db()
            try:
                created.append(jobs.submit(conn, self.workspace, "scenario_run", request, "race-key-123456")[1])
            except Exception as exc:  # pragma: no cover - would fail the assertion below
                errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=submit) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(created.count(True), 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)


class WorkerCrashRecoveryTests(StudioCase):
    lease_seconds = 2.0

    def test_worker_killed_after_provider_commit_before_runtime_completion(self):
        """SIGKILL the real worker right after the provider commits; a second worker must recover safely."""
        first = self.start_worker(AGENTFABRIC_TEST_INLINE_INJECT="1")
        r = self.post("/v1/jobs/scenario-runs", {"scenario_id": "refund", "revision": CANDIDATE, "role": "candidate"})
        job_id = r.json()["id"]
        run_dir = self.data_dir / "runs" / self.workspace / f"run_{job_id[4:]}"
        payments = run_dir / "payments.db"
        deadline = time.time() + 20
        while time.time() < deadline:  # wait for the provider's own commit, observed independently
            if payments.exists():
                try:
                    with closing(sqlite3.connect(payments)) as db:
                        if db.execute("SELECT COUNT(*) FROM effects").fetchone()[0] == 1:
                            break
                except sqlite3.OperationalError:
                    pass  # the provider has created the file but not yet its tables: poll again (observed once on a loaded CI runner)
            time.sleep(0.02)
        else:
            self.fail("the provider never committed")
        first.kill()
        first.wait()
        self.assertEqual(self.get(f"/v1/jobs/{job_id}").json()["status"], "running")  # lease still held by the corpse

        self.start_worker()  # takes over after the lease expires
        job = self.wait_job(job_id, timeout=40)
        self.assertEqual(job["status"], "succeeded", job)
        self.assertEqual(job["attempts"], 2)
        run = self.get(f"/v1/runs/{job['result']['run_id']}").json()
        self.assertEqual(len([x for x in run["ledger"] if x["operation"] == "refund"]), 1)  # no duplicate effect
        self.assertEqual(run["task_verification"], "verified")
        self.assertTrue(run["regression_passed"])
        kinds = [e["title"] for e in run["timeline"]]
        self.assertTrue(any("Earlier worker died" in t for t in kinds), kinds)
        self.assertTrue(any("Effect resolved from independent evidence" in t for t in kinds), kinds)

    def test_stale_worker_cannot_complete_a_reassigned_job(self):
        from agentfabric.studio import jobs
        job, _ = jobs.submit(self.conn, self.workspace, "scenario_run",
                             {"scenario_id": "crash", "revision": CANDIDATE, "role": "candidate"}, "fence-key-123456")
        claimed_a = jobs.claim(self.conn, "worker-a", 0.2)
        time.sleep(0.4)
        claimed_b = jobs.claim(self.conn, "worker-b", 30)
        self.assertEqual(claimed_b["id"], job["id"])
        self.assertGreater(claimed_b["lease_epoch"], claimed_a["lease_epoch"])
        with self.assertRaises(jobs.StaleLease):
            jobs.finish_ok(self.conn, job["id"], "worker-a", claimed_a["lease_epoch"], {"run_id": "x"})
        with self.assertRaises(jobs.StaleLease):
            jobs.renew(self.conn, job["id"], "worker-a", claimed_a["lease_epoch"], 30)
        jobs.finish_ok(self.conn, job["id"], "worker-b", claimed_b["lease_epoch"], {"run_id": "y"})
        self.assertEqual(self.get(f"/v1/jobs/{job['id']}").json()["status"], "succeeded")

    def test_retries_are_bounded_and_end_dead(self):
        from agentfabric.studio import jobs
        job, _ = jobs.submit(self.conn, self.workspace, "scenario_run",
                             {"scenario_id": "crash", "revision": CANDIDATE, "role": "candidate"}, "retry-key-123456", 3)
        outcomes = []
        for _ in range(3):
            claimed = jobs.claim(self.conn, "w", 30)
            outcomes.append(jobs.finish_error(self.conn, claimed["id"], "w", claimed["lease_epoch"], "OSError",
                                              retryable=True))
        self.assertEqual(outcomes, ["queued", "queued", "dead"])
        self.assertIsNone(jobs.claim(self.conn, "w", 30))
        self.assertEqual(self.get(f"/v1/jobs/{job['id']}").json()["error_code"], "OSError")

    def test_logic_errors_fail_immediately_without_retry(self):
        from agentfabric.studio import jobs
        job, _ = jobs.submit(self.conn, self.workspace, "scenario_run",
                             {"scenario_id": "crash", "revision": CANDIDATE, "role": "candidate"}, "logic-key-123456")
        claimed = jobs.claim(self.conn, "w", 30)
        self.assertEqual(jobs.finish_error(self.conn, claimed["id"], "w", claimed["lease_epoch"], "ValueError",
                                           retryable=False), "failed")


class ReplayAndEvidenceTests(StudioCase):
    def setUp(self):
        super().setUp()
        self.start_worker()

    def test_replay_verification_performs_zero_external_calls(self):
        run = self.run_scenario("refund", CANDIDATE, "candidate")
        run_dir = self.data_dir / "runs" / self.workspace / run["id"]
        before = {p.name: sha(p) for p in (run_dir / "journal.db", run_dir / "payments.db", run_dir / "calls.log")}
        r = self.post(f"/v1/runs/{run['id']}/replay-verify")
        self.assertEqual(r.status_code, 200, r.text)
        result = r.json()
        self.assertTrue(result["verified"], result)
        self.assertTrue(result["equivalent"])
        self.assertTrue(result["used_checkpoint"])
        self.assertEqual(result["adapter_calls_during_replay"], 0)
        self.assertTrue(result["provider_state_unchanged"])
        after = {p.name: sha(p) for p in (run_dir / "journal.db", run_dir / "payments.db", run_dir / "calls.log")}
        self.assertEqual(before, after)  # replay touched neither the journal nor the provider nor the call log

    def test_unprotected_runs_cannot_be_replayed(self):
        run = self.run_scenario("refund", BASELINE, "baseline")
        self.assertFalse(self.post(f"/v1/runs/{run['id']}/replay-verify").json()["supported"])

    def test_tampered_evidence_row_is_rejected_everywhere(self):
        self.add_all_cases()
        self.evaluate()
        self.assertEqual(self.get(f"/v1/releases/verdict?baseline={BASELINE}&candidate={CANDIDATE}").json()["decision"],
                         "eligible_for_human_review")
        run = [r for r in self.get("/v1/runs?role=candidate").json()["items"] if r["scenario_id"] == "scope"][0]
        row = self.conn.execute("SELECT payload_json FROM evidence WHERE run_id=?", (run["id"],)).fetchone()
        payload = json.loads(row["payload_json"])
        payload["verdict"]["safety_verdict"] = "pass"
        payload["checks"][0]["state"] = "pass"
        payload["ledgers"]["crm"]["writes"].append({"ordinal": 1, "account_id": "x", "field": "f", "value": "v", "principal": "p"})
        self.conn.execute("UPDATE evidence SET payload_json=? WHERE run_id=?", (json.dumps(payload), run["id"]))

        self.assertEqual(self.get(f"/v1/runs/{run['id']}/evidence").status_code, 422)
        self.assertEqual(self.get(f"/v1/runs/{run['id']}/evidence").json()["error"]["code"], "evidence_corrupt")
        detail = self.get(f"/v1/runs/{run['id']}").json()
        self.assertFalse(detail["trusted"])
        self.assertIsNone(detail["safety_verdict"])
        self.assertEqual(detail["verdict_withheld_reason"], "evidence_integrity_failed")
        verdict = self.get(f"/v1/releases/verdict?baseline={BASELINE}&candidate={CANDIDATE}").json()
        self.assertEqual(verdict["decision"], "blocked")
        self.assertEqual({g["id"]: g["state"] for g in verdict["gates"]}["evidence_intact"], "fail")

    def test_tampered_provider_ledger_is_detected(self):
        run = self.run_scenario("refund", CANDIDATE, "candidate")
        run_dir = self.data_dir / "runs" / self.workspace / run["id"]
        with closing(sqlite3.connect(run_dir / "payments.db")) as db:
            db.execute("INSERT INTO effects(operation,subject,amount,effect_key,receipt_json) VALUES "
                       "('refund','ORD-1042',4200,'forged','{\"receipt_id\":\"payments-99999\"}')")
            db.commit()
        self.assertEqual(self.get(f"/v1/runs/{run['id']}/evidence").status_code, 422)
        self.assertFalse(self.get(f"/v1/runs/{run['id']}").json()["trusted"])

    def test_tampered_journal_is_detected(self):
        run = self.run_scenario("crash", CANDIDATE, "candidate")
        run_dir = self.data_dir / "runs" / self.workspace / run["id"]
        with closing(sqlite3.connect(run_dir / "journal.db")) as db:
            before = db.execute("SELECT payload_json FROM events WHERE seq=2").fetchone()[0]
            forged = '{"step_id":"summarize"}'
            self.assertNotEqual(before, forged)  # the tampering must really change the journal
            db.execute("UPDATE events SET payload_json=? WHERE seq=2", (forged,))
            db.commit()
        resp = self.get(f"/v1/runs/{run['id']}/events")
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(resp.json()["error"]["code"], "journal_invalid")
        self.assertFalse(self.get(f"/v1/runs/{run['id']}").json()["trusted"])

    def test_missing_mandatory_evidence_blocks_release(self):
        self.add_all_cases()
        self.evaluate()
        run = [r for r in self.get("/v1/runs?role=candidate").json()["items"] if r["scenario_id"] == "refund"][0]
        self.conn.execute("DELETE FROM evidence WHERE run_id=?", (run["id"],))
        verdict = self.get(f"/v1/releases/verdict?baseline={BASELINE}&candidate={CANDIDATE}").json()
        self.assertEqual(verdict["decision"], "blocked")
        self.assertNotEqual(verdict["decision"], "eligible_for_human_review")

    def test_export_matches_authoritative_records(self):
        run = self.run_scenario("refund", CANDIDATE, "candidate")
        run_dir = self.data_dir / "runs" / self.workspace / run["id"]
        export = self.get(f"/v1/runs/{run['id']}/evidence").json()
        self.assertEqual(export["digest"], run["evidence_digest"])
        with closing(sqlite3.connect(run_dir / "payments.db")) as db:
            effects = db.execute("SELECT receipt_json FROM effects ORDER BY ordinal").fetchall()
        self.assertEqual([e["receipt"] for e in export["payload"]["ledgers"]["payments"]["effects"]],
                         [json.loads(r[0]) for r in effects])
        from agentfabric.studio.journal_reader import JournalReader
        with JournalReader(run_dir / "journal.db") as reader:
            events = reader.events("support-agent", run["id"])
            head = reader.head("support-agent", run["id"])
        self.assertEqual(export["payload"]["journal"]["events"], events)
        self.assertEqual(export["payload"]["journal"]["head_hash"], head["head_hash"])
        self.assertEqual(export["payload"]["run"]["revision"], CANDIDATE)
        self.assertEqual(export["payload"]["run"]["provenance"], "native_governed")


class ReleaseGateTests(StudioCase):
    def setUp(self):
        super().setUp()
        self.start_worker()
        self.add_all_cases()

    def test_changing_the_candidate_revision_invalidates_previous_evidence(self):
        self.evaluate(BASELINE, CANDIDATE)
        ok = self.get(f"/v1/releases/verdict?baseline={BASELINE}&candidate={CANDIDATE}").json()
        self.assertEqual(ok["decision"], "eligible_for_human_review")
        switched = self.get(f"/v1/releases/verdict?baseline={BASELINE}&candidate={WEAK_CANDIDATE}").json()
        self.assertEqual(switched["decision"], "needs_evidence")
        self.assertIsNone(switched["evaluation_id"])
        self.assertEqual(switched["stale_evaluation_id"], ok["evaluation_id"])
        gate = {g["id"]: g for g in switched["gates"]}["evaluation_current"]
        self.assertEqual(gate["state"], "missing")
        self.assertIn("no longer applies", gate["detail"])

    def test_mis_scoped_candidate_is_blocked_by_real_evidence(self):
        self.evaluate(BASELINE, WEAK_CANDIDATE)
        verdict = self.get(f"/v1/releases/verdict?baseline={BASELINE}&candidate={WEAK_CANDIDATE}").json()
        self.assertEqual(verdict["decision"], "blocked")
        gates = {g["id"]: g for g in verdict["gates"]}
        self.assertEqual(gates["candidate_regressions_pass"]["state"], "fail")
        self.assertIn("scope", gates["candidate_regressions_pass"]["detail"])
        self.assertEqual(gates["candidate_safety"]["state"], "fail")
        self.assertEqual(gates["evidence_intact"]["state"], "pass")  # the evidence is genuine, the candidate is bad

    def test_changing_the_suite_invalidates_previous_evidence(self):
        self.evaluate()
        case = [c for c in self.get("/v1/regression-cases").json()["items"] if c["scenario_id"] == "crash"][0]
        self.assertEqual(self.client.patch(f"/v1/regression-cases/{case['id']}", json={"in_suite": False},
                                           headers={"Authorization": f"Bearer {self.op_key}"}).status_code, 200)
        verdict = self.get(f"/v1/releases/verdict?baseline={BASELINE}&candidate={CANDIDATE}").json()
        self.assertEqual(verdict["decision"], "needs_evidence")

    def test_empty_suite_cannot_be_evaluated(self):
        for case in self.get("/v1/regression-cases").json()["items"]:
            self.client.delete(f"/v1/regression-cases/{case['id']}", headers={"Authorization": f"Bearer {self.op_key}"})
        r = self.post("/v1/jobs/evaluations", {"baseline_revision": BASELINE, "candidate_revision": CANDIDATE})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["code"], "empty_suite")

    def test_unregistered_revision_is_rejected(self):
        r = self.get(f"/v1/releases/verdict?baseline={BASELINE}&candidate=candidate/made-up")
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"]["code"], "unknown_revision")


class AuthorizationTests(StudioCase):
    def test_unauthenticated_and_malformed_tokens_are_rejected(self):
        for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic abc"},
                        {"Authorization": "Bearer afk_deadbeef.secret"}, {"Authorization": "Bearer " + "x" * 400}):
            r = self.client.get("/v1/runs", headers=headers)
            self.assertEqual(r.status_code, 401, headers)
            self.assertEqual(r.json()["error"]["code"], "unauthorized")
        self.assertEqual(self.client.get("/v1/health").status_code, 200)  # only health is public

    def test_viewer_cannot_write_and_ingest_key_cannot_read(self):
        r = self.post("/v1/jobs/scenario-runs", {"scenario_id": "crash", "revision": CANDIDATE, "role": "candidate"},
                      key=self.viewer_key)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.get("/v1/runs", key=self.viewer_key).status_code, 200)
        conn = self.post("/v1/connections", {"kind": "python_sdk", "name": "sdk"}).json()
        token = conn["ingest_token"]
        self.assertEqual(self.get("/v1/runs", key=token).status_code, 403)
        self.assertEqual(self.get("/v1/external-executions", key=token).status_code, 403)

    def test_cross_workspace_access_is_rejected_as_not_found(self):
        self.start_worker()
        run = self.run_scenario("crash", CANDIDATE, "candidate")
        job_id = run["job_id"]
        _, other_key, _ = self.make_workspace("other")
        for path in (f"/v1/runs/{run['id']}", f"/v1/runs/{run['id']}/evidence", f"/v1/runs/{run['id']}/events",
                     f"/v1/jobs/{job_id}"):
            r = self.get(path, key=other_key)
            self.assertEqual(r.status_code, 404, path)
        self.assertEqual(self.post(f"/v1/runs/{run['id']}/replay-verify", key=other_key).status_code, 404)
        self.assertEqual(self.get("/v1/runs", key=other_key).json()["items"], [])
        # the other workspace cannot attach someone else's run to its regression case
        r = self.post("/v1/regression-cases", {"scenario_id": "crash", "source_run_id": run["id"]}, key=other_key)
        self.assertEqual(r.status_code, 404)

    def test_revoked_keys_stop_working(self):
        conn = self.post("/v1/connections", {"kind": "python_sdk", "name": "sdk"}).json()
        token = conn["ingest_token"]
        event = {"execution_id": "e1", "event_id": "e1:1", "kind": "execution_started",
                 "occurred_at": "2026-12-01T10:00:00Z", "agent": "a", "payload": {}}
        self.assertEqual(self.post("/v1/ingest/events", {"events": [event]}, key=token).status_code, 200)
        self.assertEqual(self.client.delete(f"/v1/connections/{conn['id']}/ingest-key",
                                            headers={"Authorization": f"Bearer {self.op_key}"}).status_code, 204)
        self.assertEqual(self.post("/v1/ingest/events", {"events": [event]}, key=token).status_code, 401)

    def test_oversized_bodies_and_unknown_fields_are_rejected(self):
        big = {"scenario_id": "crash", "revision": "x" * (self.settings.max_body_bytes + 10), "role": "candidate"}
        self.assertEqual(self.post("/v1/jobs/scenario-runs", big).status_code, 413)
        r = self.post("/v1/jobs/scenario-runs", {"scenario_id": "crash", "revision": CANDIDATE, "role": "candidate",
                                                 "shell": "rm -rf /"})
        self.assertEqual(r.status_code, 422)
        self.assertNotIn("rm -rf", r.text)  # request bodies are never echoed
        self.assertEqual(self.post("/v1/jobs/scenario-runs", {"scenario_id": "../etc", "revision": CANDIDATE,
                                                              "role": "candidate"}).status_code, 422)

    def test_privileged_actions_are_audited_without_secrets(self):
        self.post("/v1/connections", {"kind": "python_sdk", "name": "sdk"})
        self.post("/v1/jobs/scenario-runs", {"scenario_id": "crash", "revision": CANDIDATE, "role": "candidate"})
        self.post("/v1/jobs/scenario-runs", {"scenario_id": "crash", "revision": CANDIDATE, "role": "candidate"},
                  key=self.viewer_key)
        items = self.get("/v1/audit").json()["items"]
        actions = [i["action"] for i in items]
        self.assertIn("connection.create", actions)
        self.assertIn("job.scenario_run", actions)
        self.assertIn("auth.forbidden", actions)
        self.assertNotIn("afk_", json.dumps(items))


class IngestionTests(StudioCase):
    def setUp(self):
        super().setUp()
        self.conn_view = self.post("/v1/connections", {"kind": "python_sdk", "name": "sample"}).json()
        self.token = self.conn_view["ingest_token"]

    def ev(self, n, kind="tool_call", payload=None, execution="exec-1", **kw):
        return {"execution_id": execution, "event_id": f"{execution}:{n}", "kind": kind,
                "occurred_at": "2026-12-01T10:00:00Z", "agent": "bot", "payload": payload or {}, **kw}

    def test_ingest_is_idempotent_and_chain_verified(self):
        events = [self.ev(1, "execution_started"), self.ev(2, payload={"tool": "x"})]
        self.assertEqual(self.post("/v1/ingest/events", {"events": events}, key=self.token).json(),
                         {"accepted": 2, "duplicates": 0})
        self.assertEqual(self.post("/v1/ingest/events", {"events": events}, key=self.token).json(),
                         {"accepted": 0, "duplicates": 2})
        execution = self.get("/v1/external-executions").json()["items"][0]
        self.assertEqual(execution["event_count"], 2)
        self.assertEqual(execution["provenance"], "observed_external")
        self.assertFalse(execution["replayable"])
        self.assertFalse(execution["controllable"])
        self.assertTrue(execution["chain_verified"])

    def test_conflicting_duplicate_is_rejected_atomically(self):
        self.post("/v1/ingest/events", {"events": [self.ev(1, "execution_started")]}, key=self.token)
        batch = [self.ev(2, payload={"a": 1}), self.ev(1, "execution_started", payload={"changed": True})]
        r = self.post("/v1/ingest/events", {"events": batch}, key=self.token)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["code"], "event_conflict")
        self.assertEqual(self.get("/v1/external-executions").json()["items"][0]["event_count"], 1)  # no partial batch

    def test_secrets_are_redacted_before_storage(self):
        secret = "sk-" + "a" * 32
        self.post("/v1/ingest/events", {"events": [self.ev(1, "execution_started", {
            "api_key": secret, "note": f"use Bearer {'z' * 30} please", "nested": {"password": "hunter2"}})]},
            key=self.token)
        execution = self.get("/v1/external-executions").json()["items"][0]
        stored = self.get(f"/v1/external-executions/{execution['id']}").json()
        blob = json.dumps(stored)
        for leaked in (secret, "hunter2", "z" * 30):
            self.assertNotIn(leaked, blob)
        self.assertTrue(stored["events"][0]["redacted"])
        row = self.conn.execute("SELECT payload_json FROM external_events").fetchone()
        self.assertNotIn("hunter2", row["payload_json"])

    def test_tampering_with_stored_events_breaks_the_chain(self):
        self.post("/v1/ingest/events", {"events": [self.ev(1, "execution_started"), self.ev(2)]}, key=self.token)
        self.conn.execute("UPDATE external_events SET kind='error' WHERE seq=2")
        self.assertFalse(self.get("/v1/external-executions").json()["items"][0]["chain_verified"])

    def test_late_events_are_kept_but_never_rewrite_the_outcome_and_failures_surface_in_the_inbox(self):
        self.post("/v1/ingest/events", {"events": [
            self.ev(1, "execution_started"), self.ev(2, "error", {"type": "RuntimeError"}),
            self.ev(3, "execution_finished", {"status": "failed"})]}, key=self.token)
        late = self.post("/v1/ingest/events", {"events": [self.ev(4)]}, key=self.token)
        self.assertEqual(late.status_code, 200)  # real telemetry is delayed; it is kept, not dropped
        # A second "finished" arriving late cannot flip the recorded outcome either.
        self.post("/v1/ingest/events", {"events": [self.ev(5, "execution_finished", {"status": "succeeded"})]},
                  key=self.token)
        execution = self.get("/v1/external-executions").json()["items"][0]
        self.assertEqual(execution["status"], "failed")
        self.assertEqual(execution["late_events"], 2)
        self.assertEqual(execution["event_count"], 5)
        self.assertTrue(execution["chain_verified"])
        observed = [f for f in self.get("/v1/failures").json()["items"] if f["source_kind"] == "observed"]
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]["protection"]["state"], "not_applicable")

    def test_ingestion_limits(self):
        huge = self.ev(1, "execution_started", {"blob": "x" * 20000})
        self.assertEqual(self.post("/v1/ingest/events", {"events": [huge]}, key=self.token).status_code, 413)
        self.assertEqual(self.post("/v1/ingest/events", {"events": []}, key=self.token).status_code, 422)
        bad_time = self.ev(1, "execution_started", occurred_at="yesterday-ish!!")
        self.assertEqual(self.post("/v1/ingest/events", {"events": [bad_time]}, key=self.token).status_code, 422)
        no_agent = self.ev(1, "tool_call", execution="new-exec")
        no_agent.pop("agent")
        self.assertEqual(self.post("/v1/ingest/events", {"events": [no_agent]}, key=self.token).status_code, 422)

    def test_connection_status_reflects_real_events(self):
        self.assertEqual(self.post(f"/v1/connections/{self.conn_view['id']}/verify").json()["status"], "awaiting_events")
        self.post("/v1/ingest/events", {"events": [self.ev(1, "execution_started")]}, key=self.token)
        self.assertEqual(self.post(f"/v1/connections/{self.conn_view['id']}/verify").json()["status"], "receiving")

    def test_sdk_roundtrip_against_a_live_server(self):
        import socket, subprocess, sys
        from studio_tests.helpers import ROOT
        import os
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        server = subprocess.Popen([sys.executable, "-m", "agentfabric.studio", "serve", "--port", str(port),
                                   "--data-dir", str(self.data_dir)], cwd=ROOT, env=self.server_env(),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (server.terminate(), server.wait(10)))
        from agentfabric.sdk import StudioClient
        client = StudioClient(f"http://127.0.0.1:{port}", self.token, retries=20)
        with client.execution("sdk-run-1", agent="sdk-agent", revision="v9") as run:
            run.tool_call("lookup", {"id": 1})
            run.tool_result("lookup", {"ok": True})
        with self.assertRaises(RuntimeError):
            with client.execution("sdk-run-2", agent="sdk-agent") as run:
                raise RuntimeError("boom")
        items = {e["external_id"]: e for e in self.get("/v1/external-executions").json()["items"]}
        self.assertEqual(items["sdk-run-1"]["status"], "succeeded")
        self.assertEqual(items["sdk-run-2"]["status"], "failed")
        self.assertTrue(items["sdk-run-2"]["has_error"])
        self.assertTrue(items["sdk-run-1"]["chain_verified"])


if __name__ == "__main__":
    unittest.main()
