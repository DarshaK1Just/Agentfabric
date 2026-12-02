"""Phase F: restricted permissions, cancellation, approval-gated actions, audited reconciliation of uncertain effects."""
import json
import os
import stat
import unittest
from unittest import mock

from agentfabric.studio import __main__ as cli
from agentfabric.studio.auth import create_key

from .helpers import CANDIDATE, StudioCase

POLICY = {"policy_version": 1, "rules": [
    {"id": "refund-small", "tool": "issue_refund", "when": [{"path": "amount", "op": "le", "value": 5000}], "decision": "allow"},
    {"id": "refund-large", "tool": "issue_refund", "environments": ["production"], "decision": "require_approval",
     "destructive": True, "approval_ttl_seconds": 60},
    {"id": "no-delete", "tool": "delete_account", "decision": "deny"}]}


class GovernanceCase(StudioCase):
    def setUp(self):
        super().setUp()
        _, self.approver = create_key(self.conn, self.workspace, "operator", "approver", permissions=["approve"])
        _, self.reconciler = create_key(self.conn, self.workspace, "operator", "reconciler", permissions=["reconcile"])
        self.agent = self.post("/v1/connections", {"kind": "python_sdk", "name": "agent"}).json()["ingest_token"]
        self.policy = self.post("/v1/action-policies", {"name": "support", "spec": POLICY}).json()

    def ask(self, tool="issue_refund", env="production", args=None, key=None, idem=None, **extra):
        body = {"policy_id": self.policy["id"], "tool": tool, "environment": env, "args": args or {"amount": 100}, **extra}
        return self.post("/v1/action-requests", body, key=key or self.agent, idem=idem)

    def decide(self, request_id, decision="approve", key=None):
        return self.post(f"/v1/action-requests/{request_id}/decision", {"decision": decision}, key=key or self.approver)

    def consume(self, request_id, args, key=None):
        return self.post(f"/v1/action-requests/{request_id}/consume", {"args": args}, key=key or self.agent)

    def audit_dump(self):
        return str([tuple(r) for r in self.conn.execute("SELECT * FROM audit_log")])


class PermissionTests(GovernanceCase):
    def test_restricted_permissions_are_issued_only_out_of_band_and_only_to_operators(self):
        with self.assertRaises(ValueError):
            create_key(self.conn, self.workspace, "viewer", "x", permissions=["approve"])
        with self.assertRaises(ValueError):
            create_key(self.conn, self.workspace, "operator", "x", permissions=["root"])
        env_file = os.path.join(self.data_dir, "k.env")
        with mock.patch.dict(os.environ, {"AGENTFABRIC_DATABASE_URL": self.database_url} if self.database_url else {}):
            self.assertEqual(cli.main(["issue-key", "--workspace", "demo", "--label", "cli", "--permission", "approve", "--env-file", env_file,
                                       "--data-dir", str(self.data_dir)]), 0)
        self.assertEqual(stat.S_IMODE(os.stat(env_file).st_mode), 0o600)
        with open(env_file) as handle:
            token = handle.read().split("=", 1)[1].strip()
        request_id = self.ask(args={"amount": 99999}, key=self.agent).json()["id"]
        self.assertEqual(self.decide(request_id, key=token).status_code, 200)
        # there is no HTTP endpoint that grants permissions
        for path in ("/v1/keys", "/v1/api-keys", "/v1/permissions"):
            self.assertIn(self.post(path, {"permissions": ["approve"]}).status_code, (404, 405))


class CancellationTests(GovernanceCase):
    def test_a_queued_job_is_cancelled_before_it_ever_starts(self):
        job = self.post("/v1/jobs/scenario-runs", {"scenario_id": "refund", "revision": CANDIDATE, "role": "candidate"}).json()
        self.assertEqual(job["status"], "queued")
        r = self.post(f"/v1/jobs/{job['id']}/cancel")
        self.assertEqual((r.status_code, r.json()["status"], r.json()["error_code"]), (200, "failed", "cancelled"))
        self.start_worker()
        import time
        time.sleep(1.0)
        self.assertEqual(self.get("/v1/runs").json()["items"], [])  # nothing executed
        self.assertEqual(self.post(f"/v1/jobs/{job['id']}/cancel").status_code, 409)  # finished jobs are not cancellable
        self.assertEqual(self.post("/v1/jobs/job_nope/cancel").status_code, 404)
        self.assertEqual(self.post(f"/v1/jobs/{job['id']}/cancel", key=self.viewer_key).status_code, 403)

    def test_a_running_job_records_the_request_and_says_what_it_cannot_undo(self):
        self.add_all_cases()
        job = self.post("/v1/jobs/evaluations", {"baseline_revision": "baseline/unprotected-v1.0", "candidate_revision": CANDIDATE}).json()
        self.conn.execute("UPDATE jobs SET status='running', lease_owner='w', lease_expires_ts=9999999999 WHERE id=?", (job["id"],))
        first = self.post(f"/v1/jobs/{job['id']}/cancel").json()
        self.assertEqual((first["status"], first["cancel_requested"]), ("running", True))
        self.assertTrue(self.post(f"/v1/jobs/{job['id']}/cancel").json()["cancel_requested"])  # idempotent

    def test_a_worker_honours_a_cancel_request_at_the_next_safe_boundary(self):
        self.add_all_cases()
        job = self.post("/v1/jobs/evaluations", {"baseline_revision": "baseline/unprotected-v1.0", "candidate_revision": CANDIDATE}).json()
        self.conn.execute("UPDATE jobs SET cancel_requested_at='2026-12-01T10:00:00.000Z' WHERE id=?", (job["id"],))
        self.start_worker()
        done = self.wait_job(job["id"])
        self.assertEqual((done["status"], done["error_code"]), ("failed", "cancelled"))
        self.assertEqual(self.get("/v1/runs").json()["items"], [])  # stopped before the first pair was dispatched
        evals = self.get("/v1/evaluations").json()["items"]
        self.assertTrue(all(e["status"] != "complete" for e in evals))


class BackpressureTests(GovernanceCase):
    max_active_jobs = 2

    def test_new_work_is_refused_when_the_queue_is_full_but_replays_and_cancellation_still_work(self):
        make = lambda i: self.post("/v1/jobs/scenario-runs", {"scenario_id": "refund", "revision": CANDIDATE, "role": "candidate"}, idem=f"bp-key-000{i}")
        first, second = make(1), make(2)
        self.assertEqual((first.status_code, second.status_code), (202, 202))
        full = make(3)
        self.assertEqual((full.status_code, full.json()["error"]["code"]), (429, "queue_full"))
        self.assertEqual(make(1).json()["id"], first.json()["id"])  # an idempotent replay is still answered
        self.assertEqual(self.post(f"/v1/jobs/{first.json()['id']}/cancel").status_code, 200)  # freeing a slot...
        self.assertEqual(make(3).status_code, 202)  # ...admits new work


class ActionApprovalTests(GovernanceCase):
    def test_policy_safeguards_at_registration(self):
        bad = lambda spec: self.post("/v1/action-policies", {"name": "x", "spec": spec})
        r = bad({"policy_version": 1, "rules": [{"id": "r", "tool": "t", "decision": "allow", "destructive": True}]})
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "destructive_requires_approval"))
        for spec in ({"policy_version": 2, "rules": []}, {"policy_version": 1, "environments": ["prod"], "rules": [{"id": "r", "tool": "t", "decision": "deny"}]},
                     {"policy_version": 1, "rules": [{"id": "r", "tool": "t", "decision": "run", "cmd": "id"}]},
                     {"policy_version": 1, "rules": [{"id": "r", "tool": "t", "decision": "deny", "when": [{"path": "a", "op": "eval", "value": 1}]}]}):
            self.assertEqual(bad(spec).status_code, 422, spec)
        again = self.post("/v1/action-policies", {"name": "support", "spec": POLICY})
        self.assertEqual((again.status_code, again.json()["id"]), (200, self.policy["id"]))  # same content, same version

    def test_decisions_follow_the_policy_deny_by_default_and_environment_scoped(self):
        small = self.ask(args={"amount": 100}).json()
        self.assertEqual((small["status"], small["rule_id"]), ("allowed", "refund-small"))
        large = self.ask(args={"amount": 90000}).json()
        self.assertEqual((large["status"], large["rule_id"], large["destructive"]), ("pending", "refund-large", True))
        staging = self.ask(env="staging", args={"amount": 90000}).json()  # the large-refund rule only governs production
        self.assertEqual((staging["status"], staging["reason"]), ("denied", "no_matching_rule"))
        self.assertEqual(self.ask(tool="delete_account", args={}).json()["status"], "denied")
        self.assertEqual(self.ask(tool="unlisted_tool", args={}).json()["reason"], "no_matching_rule")
        # An undecidable condition never yields "allow": the small-refund rule does not match, so production falls to
        # the approval rule, and an ungoverned environment is denied outright.
        self.assertEqual(self.ask(args={"currency": "usd"}).json()["status"], "pending")
        self.assertEqual(self.ask(env="staging", args={"currency": "usd"}).json()["status"], "denied")

    def test_approval_requires_permission_another_person_and_is_single_use_for_exact_args(self):
        args = {"amount": 90000, "order_id": "A-1"}
        request = self.ask(args=args).json()
        self.assertEqual(self.decide(request["id"], key=self.op_key).status_code, 403)         # operator without approve
        own = create_key(self.conn, self.workspace, "operator", "self-approver", permissions=["approve"])[1]
        self.assertEqual(self.consume(request["id"], args).json()["error"]["code"], "not_authorized")  # still pending
        self.assertEqual(self.decide(request["id"], key=self.agent).status_code, 403)         # an ingest key can never decide
        approved = self.decide(request["id"])
        self.assertEqual((approved.status_code, approved.json()["status"]), (200, "approved"))
        self.assertEqual(self.decide(request["id"]).json()["error"]["code"], "not_pending")    # decided once
        wrong = self.consume(request["id"], {**args, "amount": 90001})
        self.assertEqual((wrong.status_code, wrong.json()["error"]["code"]), (409, "args_mismatch"))
        self.assertEqual(self.consume(request["id"], args, key=self.op_key).json()["error"]["code"], "not_requester")
        used = self.consume(request["id"], args)
        self.assertEqual((used.status_code, used.json()["status"]), (200, "consumed"))
        again = self.consume(request["id"], args)
        self.assertEqual((again.status_code, again.json()["error"]["code"]), (409, "already_consumed"))
        self.assertTrue(own)

    def test_separation_of_duties_when_the_requester_holds_the_approve_permission(self):
        _, requester = create_key(self.conn, self.workspace, "operator", "dual", permissions=["approve"])
        request = self.ask(args={"amount": 90000}, key=requester).json()
        r = self.decide(request["id"], key=requester)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "separation_of_duties"))

    def test_rejected_and_expired_requests_cannot_be_redeemed(self):
        rejected = self.ask(args={"amount": 90000}).json()
        self.assertEqual(self.decide(rejected["id"], "reject").json()["status"], "rejected")
        self.assertEqual(self.consume(rejected["id"], {"amount": 90000}).json()["error"]["code"], "not_authorized")
        stale = self.ask(args={"amount": 80000}).json()
        self.conn.execute("UPDATE action_requests SET expires_at='2020-01-01T00:00:00.000Z' WHERE id=?", (stale["id"],))
        self.assertEqual(self.get(f"/v1/action-requests/{stale['id']}").json()["status"], "expired")
        self.assertEqual(self.decide(stale["id"]).json()["error"]["code"], "not_pending")
        self.assertEqual(self.consume(stale["id"], {"amount": 80000}).json()["error"]["code"], "not_authorized")

    def test_idempotency_isolation_and_audit_without_arguments(self):
        first = self.ask(args={"amount": 7, "api_key": "sk_live_SECRETSECRETSECRET"}, idem="ask-key-0001")
        replay = self.ask(args={"amount": 7, "api_key": "sk_live_SECRETSECRETSECRET"}, idem="ask-key-0001")
        self.assertEqual((first.status_code, replay.status_code, replay.json()["id"]), (201, 200, first.json()["id"]))
        conflict = self.ask(args={"amount": 8}, idem="ask-key-0001")
        self.assertEqual((conflict.status_code, conflict.json()["error"]["code"]), (409, "idempotency_conflict"))
        stored = first.json()
        self.assertNotIn("SECRETSECRET", json.dumps(stored))  # redacted for approvers
        self.assertEqual(stored["status"], "allowed")
        self.assertNotIn("SECRETSECRET", self.audit_dump())
        self.assertEqual(self.consume(stored["id"], {"amount": 7, "api_key": "sk_live_SECRETSECRETSECRET"}).status_code, 200)  # digest is over the original
        # visibility and roles
        other_agent = create_key(self.conn, self.workspace, "ingest", "other")[1]
        self.assertEqual(self.get(f"/v1/action-requests/{stored['id']}", key=other_agent).status_code, 404)
        self.assertEqual(self.get(f"/v1/action-requests/{stored['id']}", key=self.agent).status_code, 200)
        self.assertEqual(self.ask(key=self.viewer_key).status_code, 403)
        _, other_ws_key, _ = self.make_workspace("other")
        self.assertEqual(self.get(f"/v1/action-requests/{stored['id']}", key=other_ws_key).status_code, 404)
        actions = [r["action"] for r in self.conn.execute("SELECT action FROM audit_log")]
        self.assertTrue({"action.request", "action.consume"} <= set(actions))

    def test_contracts_can_require_authorization_issued_by_the_control_plane(self):
        def run(execution, *, ask_first):
            args = {"amount": 100}
            if ask_first:
                request = self.ask(args=args, execution_ref=execution).json()
                self.assertEqual(self.consume(request["id"], args).status_code, 200)
            ev = lambda kind, payload, n: {"execution_id": execution, "event_id": f"{execution}:{n}", "kind": kind, "agent": "a",
                                            "occurred_at": f"2026-12-01T10:00:0{n}.000Z", "payload": payload}
            events = [ev("execution_started", {}, 1), ev("tool_call", {"tool": "issue_refund", "args": args}, 2),
                      ev("tool_result", {"tool": "issue_refund", "result": {"ok": True}}, 3), ev("execution_finished", {"status": "succeeded"}, 4)]
            self.assertEqual(self.post("/v1/ingest/events", {"events": events}, key=self.agent).status_code, 200)
            return next(e["id"] for e in self.get("/v1/external-executions").json()["items"] if e["external_id"] == execution)
        contract = self.post("/v1/contracts", {"name": "cp-auth", "spec": {"contract_version": 1, "assertions": [
            {"id": "authorized-by-control-plane", "type": "authorized", "tool": "issue_refund", "source": "control_plane"}]}}).json()
        good = self.post(f"/v1/contracts/{contract['id']}/evaluations", {"execution_id": run("exec-good", ask_first=True)}).json()
        self.assertEqual(good["verdict"], "pass")
        bypass = self.post(f"/v1/contracts/{contract['id']}/evaluations", {"execution_id": run("exec-bypass", ask_first=False)}).json()
        self.assertEqual(bypass["verdict"], "fail")
        self.assertEqual(bypass["result"]["assertions"][0]["reason"], "call_without_control_plane_authorization")


class ReconciliationTests(GovernanceCase):
    def uncertain_run(self):
        self.start_worker()
        return self.run_scenario("unknown", CANDIDATE, "candidate")

    def test_uncertain_effects_are_reconciled_only_by_a_permitted_key_against_provider_evidence(self):
        run = self.uncertain_run()
        self.assertEqual(run["execution_status"], "uncertain")
        before = self.get(f"/v1/runs/{run['id']}/evidence").json()
        listing = self.get(f"/v1/runs/{run['id']}/uncertain-effects").json()
        self.assertEqual(len(listing["items"]), 1)
        step = listing["items"][0]["step_id"]
        body = {"step_id": step, "outcome": "applied", "evidence": {"source": "payments dashboard", "reference": "capture cap_123 settled"}}
        r = self.post(f"/v1/runs/{run['id']}/reconcile", body)  # plain operator key
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "forbidden"))
        self.assertEqual(self.post(f"/v1/runs/{run['id']}/reconcile", body, key=self.viewer_key).status_code, 403)
        lie = self.post(f"/v1/runs/{run['id']}/reconcile", {**body, "outcome": "not_applied"}, key=self.reconciler)
        self.assertEqual((lie.status_code, lie.json()["error"]["code"]), (409, "contradicts_provider_evidence"))
        for bad in ({"evidence": {"source": "x"}}, {"evidence": {"source": " ", "reference": "y"}}, {"step_id": "nope"}):
            self.assertIn(self.post(f"/v1/runs/{run['id']}/reconcile", {**body, **bad}, key=self.reconciler).status_code, (409, 422))
        ok = self.post(f"/v1/runs/{run['id']}/reconcile", body, key=self.reconciler)
        self.assertEqual(ok.status_code, 201, ok.text)
        made = ok.json()
        self.assertEqual((made["outcome"], made["provenance"], made["independent_check"]["applied"]), ("applied", "operator_attested", True))
        self.assertEqual(len(made["evidence_digest"]), 64)
        again = self.post(f"/v1/runs/{run['id']}/reconcile", body, key=self.reconciler)
        self.assertEqual(again.json()["error"]["code"], "already_reconciled")
        # it is an overlay: the sealed evidence and verdict are untouched, and the original uncertainty stays verifiable
        after = self.get(f"/v1/runs/{run['id']}/evidence").json()
        self.assertEqual(before, after)
        self.assertEqual(self.get(f"/v1/runs/{run['id']}").json()["execution_status"], "uncertain")
        self.assertTrue(self.get(f"/v1/runs/{run['id']}/uncertain-effects").json()["items"][0]["reconciled"])
        dump = self.audit_dump()
        self.assertIn("run.reconcile", dump)
        self.assertNotIn("capture cap_123", dump)  # evidence body is not copied into the audit log

    def test_runs_without_uncertainty_cannot_be_reconciled(self):
        self.start_worker()
        run = self.run_scenario("refund", CANDIDATE, "candidate")
        r = self.post(f"/v1/runs/{run['id']}/reconcile", {"step_id": "issue_refund", "outcome": "applied",
                                                             "evidence": {"source": "s", "reference": "r"}}, key=self.reconciler)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "not_uncertain"))
        self.assertEqual(self.get(f"/v1/runs/{run['id']}/uncertain-effects").json()["items"], [])


if __name__ == "__main__":
    unittest.main()
