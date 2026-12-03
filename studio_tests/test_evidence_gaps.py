"""Evidence gaps and authorized, read-only verification planning."""
import json
from pathlib import Path

from .helpers import has_module, secrets_required, studio_required
from .test_connectors import TOKEN, Servers, Service, manifest
from .test_intelligence import IntelligenceCase, sid, sp, tid

if has_module("fastapi"):
    from agentfabric.studio.auth import create_key
    from agentfabric.studio.vault import generate_key

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "docs" / "contracts" / "evidence-gap-verification-plan.schema.json").read_text())
STEP_PROPS = SCHEMA["properties"]["plan"]["properties"]["steps"]["items"]["properties"]


@secrets_required
class GapCase(IntelligenceCase):
    connector_allow_private = True
    secret_keys = "k1:" + (generate_key() if has_module("cryptography") else "")

    def setUp(self):
        super().setUp()
        self.svc = Servers()
        self.addCleanup(self.svc.close)
        _, self.admin = create_key(self.conn, self.workspace, "operator", "secrets-admin", permissions=["secrets"])
        self.post("/v1/connectors/catalog/import", {"entries": [manifest()]}, key=self.admin)
        self.cid = self.post("/v1/connectors", {"entry_id": "acme.orders", "name": "ledger", "base_url": self.svc.url, "credential": TOKEN,
                                                "expected_account": "acct_alpha", "expected_environment": "test"}, key=self.admin).json()["id"]
        self.post(f"/v1/connectors/{self.cid}/pull", key=self.admin)
        self.post(f"/v1/connectors/{self.cid}/grant", {"level": "L2"}, key=self.admin)
        self.post(f"/v1/connectors/{self.cid}/verify", key=self.admin)
        self.post(f"/v1/connectors/{self.cid}/grant", {"level": "L3"}, key=self.admin)

    def bind(self, name="orders-paid"):
        r = self.post("/v1/intelligence/bindings", {"name": name, "connector_id": self.cid, "object": "order", "id_attribute": "order.id", "field": "status", "expected": "paid"})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def ok_trace(self, n, order="ord_0001", status=200):
        self.send(sp(tid(n), sid(n * 10 + 1), "frontend", "POST /pay", 0, 100, status=status, attrs={"order.id": order}))

    def gaps(self, n):
        r = self.get(f"/v1/intelligence/traces/{tid(n)}/evidence-gaps")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def make_plan(self, n):
        r = self.post(f"/v1/intelligence/traces/{tid(n)}/verification-plans")
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def approve(self, plan, step, key=None):
        return self.post(f"/v1/intelligence/verification-plans/{plan}/steps/{step}/approve", key=key)

    def execute(self, plan, step, key=None):
        return self.post(f"/v1/intelligence/verification-plans/{plan}/steps/{step}/execute", key=key)

    def object_reads(self):
        return [p for p in Service.requests if p.startswith("/v1/orders/")]


@studio_required
class GapReportTests(GapCase):
    def test_a_success_without_independent_confirmation_is_a_gap_with_a_proposed_read_only_plan(self):
        self.bind()
        self.ok_trace(1)
        report = self.gaps(1)
        self.assertEqual([g["kind"] for g in report["gaps"]], ["no_independent_outcome"])
        self.assertEqual(report["gaps"][0]["blocks"], ["business_outcome"])
        self.assertEqual(report["plan"]["plan_id"], None)
        step = report["plan"]["steps"][0]
        self.assertEqual((step["action"], step["side_effects"], step["can_run"], step["authorization"]["state"], step["blocked_by"]),
                         ("readonly_provider_read", "none", True, "not_requested", []))
        self.assertEqual((step["identifier"], step["identifier_source"]), ("ord_0001", {"kind": "span_attribute", "key": "order.id"}))
        self.assertIsNone(report["abstention"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM verification_plans").fetchone()[0], 0, "the report saves nothing")
        self.assertEqual(self.object_reads(), [], "the report reads no provider")

    def test_without_any_binding_the_report_abstains_and_says_why(self):
        self.ok_trace(2)
        report = self.gaps(2)
        self.assertEqual(report["gaps"][0]["kind"], "no_independent_outcome")
        self.assertEqual(report["gaps"][0]["resolvable_by"], [])
        self.assertTrue(report["abstention"]["abstained"])
        self.assertIn("No authorized", report["abstention"]["reasons"][0])
        self.assertEqual(report["plan"]["steps"], [])

    def test_a_binding_whose_connector_authority_lapsed_is_a_blocked_step_and_an_abstention(self):
        self.bind()
        self.client.patch(f"/v1/connectors/{self.cid}", json={"expected_environment": "live"}, headers={"Authorization": f"Bearer {self.admin}"})
        self.ok_trace(3)
        report = self.gaps(3)
        self.assertEqual(report["gaps"][0]["kind"], "provider_authority_unverified")
        step = report["plan"]["steps"][0]
        self.assertEqual((step["can_run"], "authority_unverified" in step["blocked_by"]), (False, True))
        self.assertTrue(report["abstention"]["abstained"])

    def test_a_trace_without_the_identifier_attribute_is_named_as_such(self):
        self.bind()
        self.send(sp(tid(4), sid(41), "frontend", "POST /pay", 0, 100, status=200))
        report = self.gaps(4)
        self.assertEqual(report["gaps"][0]["kind"], "identifier_not_in_telemetry")
        self.assertIn("identifier_absent", report["plan"]["steps"][0]["blocked_by"])

    def test_incomplete_telemetry_blocks_completeness_root_cause_and_outcome_and_can_only_wait_or_ask(self):
        self.bind()
        self.send(sp(tid(5), sid(52), "worker", "job", 5, 50, parent=sid(51), attrs={"order.id": "ord_0001"}))
        report = self.gaps(5)
        gap = next(g for g in report["gaps"] if g["kind"] == "missing_spans")
        self.assertEqual(set(gap["blocks"]), {"completeness", "root_cause", "business_outcome"})
        actions = {s["action"]: s for s in report["plan"]["steps"]}
        self.assertTrue(actions["await_late_telemetry"]["can_run"])
        self.assertEqual((actions["ask_exporter_owner"]["can_run"], actions["ask_exporter_owner"]["blocked_by"]), (False, ["manual_action"]))
        self.assertEqual(report["observed_application_outcome"], "indeterminate")

    def test_a_reported_failure_proposes_a_read_to_learn_whether_the_effect_happened_but_only_with_a_usable_binding(self):
        self.send(sp(tid(6), sid(61), "frontend", "POST /pay", 0, 100, status=504, error="Timeout", attrs={"order.id": "ord_0001"}))
        self.assertEqual(self.gaps(6)["gaps"], [], "without a binding nothing could be proposed, and the failure is already an observation")
        self.bind()
        report = self.gaps(6)
        self.assertEqual([g["kind"] for g in report["gaps"]], ["no_independent_outcome"])
        self.assertIn("retry could duplicate", report["gaps"][0]["why_it_matters"])
        self.assertEqual([(s["action"], s["can_run"]) for s in report["plan"]["steps"]], [("readonly_provider_read", True)])

    def test_investigation_and_assurance_surface_the_open_gaps(self):
        binding = self.bind()
        self.ok_trace(7)
        inv = self.get(f"/v1/intelligence/traces/{tid(7)}/investigation").json()
        assure = self.get(f"/v1/intelligence/traces/{tid(7)}/assurance?binding={binding['id']}").json()
        for body in (inv, assure):
            self.assertEqual(body["open_evidence_gaps"], [{"kind": "no_independent_outcome", "blocks": ["business_outcome"]}])

    def test_every_reported_step_conforms_to_the_published_schema(self):
        self.bind()
        self.send(sp(tid(8), sid(82), "worker", "job", 5, 50, parent=sid(81), attrs={"order.id": "ord_0001"}))
        plan = self.make_plan(8)
        for step in plan["plan"]["steps"] + self.gaps(8)["plan"]["steps"]:
            self.assertLessEqual(set(step) - {"status", "identifier", "binding_id", "result", "cost", "resolves"}, set(STEP_PROPS) | {"step_id"})
            self.assertIn(step["action"], STEP_PROPS["action"]["enum"])
            self.assertEqual(step["side_effects"], "none")
            self.assertTrue(set(step["blocked_by"]) <= set(STEP_PROPS["blocked_by"]["items"]["enum"]), step["blocked_by"])
            self.assertIn(step["authorization"]["state"], STEP_PROPS["authorization"]["properties"]["state"]["enum"])
        self.assertIn(plan["plan"]["status"], SCHEMA["properties"]["plan"]["properties"]["status"]["enum"])


@studio_required
class VerificationPlanExecutionTests(GapCase):
    def read_plan(self, n):
        self.bind()
        self.ok_trace(n, "ord_0003")
        plan = self.make_plan(n)
        step = next(s for s in plan["plan"]["steps"] if s["action"] == "readonly_provider_read")
        return plan["plan"]["plan_id"], step["step_id"]

    def test_nothing_runs_without_approval_and_an_approved_step_records_new_evidence_exactly_once(self):
        plan, step = self.read_plan(10)
        before = self.object_reads()
        refused = self.execute(plan, step)
        self.assertEqual((refused.status_code, refused.json()["error"]["message"]), (409, "Execution refused: not_authorized"))
        self.assertEqual(self.object_reads(), before, "no provider was contacted")
        approved = self.approve(plan, step).json()["plan"]["steps"][0]
        self.assertEqual((approved["authorization"]["state"], approved["status"]), ("approved", "approved"))
        self.assertIn("expires_at", approved["authorization"])
        done = self.execute(plan, step)
        self.assertEqual(done.status_code, 200, done.text)
        result = done.json()["plan"]["steps"][0]
        self.assertEqual((result["status"], result["result"]["classification"], result["result"]["provider_account"]), ("done", "other", "acct_alpha"))
        self.assertEqual(len(self.object_reads()), 1, "one read-only GET, never a repeat")
        again = self.execute(plan, step).json()
        self.assertTrue(again["already_executed"])
        self.assertEqual(len(self.object_reads()), 1, "executing again returns the stored result without reading the provider")
        assure = self.get(f"/v1/intelligence/traces/{tid(10)}/assurance", params={"binding": self.get('/v1/intelligence/bindings').json()['items'][0]['id']}).json()
        self.assertEqual((assure["independent_outcome"], assure["discrepancy"], assure["provider_value"]),
                         ("verified_other_state", "claimed_success_differs_from_provider_state", "refunded"))
        self.assertEqual(self.gaps(10)["gaps"], [], "the gap is closed by the new evidence")
        evidence = self.get(f"/v1/intelligence/traces/{tid(10)}/verification-evidence").json()["items"]
        self.assertEqual((len(evidence), evidence[0]["plan_id"], evidence[0]["step_id"], evidence[0]["integrity"]), (1, plan, step, True))
        self.assertEqual(Service.writes, [])

    def test_approval_is_per_step_and_viewers_cannot_approve_or_execute(self):
        self.bind()
        self.bind("orders-paid-b")
        self.ok_trace(11, "ord_0003")
        plan = self.make_plan(11)
        reads = [s for s in plan["plan"]["steps"] if s["action"] == "readonly_provider_read"]
        self.assertEqual(len(reads), 2)
        a, b = reads[0]["step_id"], reads[1]["step_id"]
        self.assertIn(self.approve(plan["plan"]["plan_id"], a, key=self.viewer_key).status_code, (401, 403), "a viewer in the same workspace cannot approve")
        self.assertIn(self.execute(plan["plan"]["plan_id"], a, key=self.viewer_key).status_code, (401, 403), "nor execute")
        self.assertIn(self.post(f"/v1/intelligence/traces/{tid(11)}/verification-plans", key=self.viewer_key).status_code, (401, 403), "nor create a plan")
        self.assertEqual(self.get(f"/v1/intelligence/verification-plans/{plan['plan']['plan_id']}", key=self.viewer_key).status_code, 200, "but can read it")
        self.approve(plan["plan"]["plan_id"], a)
        self.assertEqual(self.execute(plan["plan"]["plan_id"], b).status_code, 409, "approving step A does not authorize step B")
        self.assertEqual(self.execute(plan["plan"]["plan_id"], a).status_code, 200)

    def test_authority_that_changes_after_approval_stops_execution_before_any_read(self):
        plan, step = self.read_plan(12)
        self.approve(plan, step)
        self.client.patch(f"/v1/connectors/{self.cid}", json={"expected_environment": "live"}, headers={"Authorization": f"Bearer {self.admin}"})
        before = list(Service.requests)
        r = self.execute(plan, step)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(Service.requests, before, "the provider was not contacted with changed authority")
        self.assertEqual(self.get(f"/v1/intelligence/traces/{tid(12)}/verification-evidence").json()["items"], [])

    def test_expired_approval_and_expired_plan_are_refused(self):
        plan, step = self.read_plan(13)
        self.approve(plan, step)
        self.conn.execute("UPDATE verification_steps SET approval_expires_at='2020-01-01T00:00:00.000Z' WHERE id=?", (step,))
        self.conn.commit()
        r = self.execute(plan, step)
        self.assertEqual((r.status_code, r.json()["error"]["message"]), (409, "Execution refused: approval_expired"))
        self.conn.execute("UPDATE verification_plans SET expires_at='2020-01-01T00:00:00.000Z' WHERE id=?", (plan,))
        self.conn.commit()
        self.assertEqual(self.approve(plan, step).json()["error"]["code"], "plan_expired")
        view = self.get(f"/v1/intelligence/verification-plans/{plan}").json()["plan"]
        self.assertEqual(view["status"], "expired")
        self.assertFalse(view["steps"][0]["can_run"])

    def test_an_unreachable_provider_ends_in_a_recorded_failure_and_a_new_gap_not_a_retry(self):
        plan, step = self.read_plan(14)
        self.approve(plan, step)
        self.svc.close()
        done = self.execute(plan, step).json()["plan"]["steps"][0]
        self.assertEqual(done["status"], "failed")
        self.assertEqual(done["result"]["status"], "unavailable")
        report = self.gaps(14)
        self.assertIn("provider_unavailable", [g["kind"] for g in report["gaps"]])

    def test_manual_steps_cannot_be_approved_or_run(self):
        self.bind()
        self.send(sp(tid(15), sid(152), "worker", "job", 5, 50, parent=sid(151), attrs={"order.id": "ord_0001"}))
        plan = self.make_plan(15)
        manual = next(s for s in plan["plan"]["steps"] if s["action"] == "ask_exporter_owner")
        r = self.approve(plan["plan"]["plan_id"], manual["step_id"])
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "manual_step"))

    def test_a_telemetry_recheck_records_whether_the_gap_closed_without_touching_the_verdict(self):
        self.bind()
        self.send(sp(tid(16), sid(162), "worker", "job", 5, 50, parent=sid(161), attrs={"order.id": "ord_0001"}))
        plan = self.make_plan(16)
        wait = next(s for s in plan["plan"]["steps"] if s["action"] == "await_late_telemetry")
        self.approve(plan["plan"]["plan_id"], wait["step_id"])
        first = self.execute(plan["plan"]["plan_id"], wait["step_id"]).json()["plan"]["steps"][0]["result"]
        self.assertEqual((first["kind"], first["gap_resolved"]), ("telemetry_recheck", False))
        self.send(sp(tid(16), sid(161), "frontend", "POST /pay", 0, 100, status=200, attrs={"order.id": "ord_0001"}))
        self.assertNotIn("missing_spans", [g["kind"] for g in self.gaps(16)["gaps"]], "the late root arrived; a fresh report no longer lists the gap")

    def test_plans_are_tenant_scoped_and_creation_is_operator_only(self):
        plan, step = self.read_plan(17)
        _, other_op, other_viewer = self.make_workspace("other-tenant")
        self.assertEqual(self.get(f"/v1/intelligence/verification-plans/{plan}", key=other_viewer).status_code, 404)
        self.assertEqual(self.approve(plan, step, key=other_op).status_code, 404)
        self.assertEqual(self.execute(plan, step, key=other_op).status_code, 404)
        self.assertIn(self.post(f"/v1/intelligence/traces/{tid(17)}/verification-plans", key=other_viewer).status_code, (401, 403))

    def test_an_observation_only_connector_never_appears_as_a_verification_step(self):
        self.post("/v1/connectors/catalog/import", {"entries": [manifest(id="acme.watcher")]}, key=self.admin)
        other = self.post("/v1/connectors", {"entry_id": "acme.watcher", "name": "watcher", "base_url": self.svc.url, "credential": TOKEN}, key=self.admin).json()
        self.post(f"/v1/connectors/{other['id']}/pull", key=self.admin)
        self.post(f"/v1/connectors/{other['id']}/grant", {"level": "L2"}, key=self.admin)
        self.ok_trace(18)
        report = self.gaps(18)
        self.assertEqual(report["plan"]["steps"], [])
        self.assertTrue(report["abstention"]["abstained"])
