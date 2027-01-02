"""Integrated bulk persistence through connector-backed verification and intelligence projection."""

from unittest import mock

from .helpers import studio_required
from .test_evidence_gaps import GapCase
from .test_intelligence import sid, sp, tid

if studio_required is not None:
    from agentfabric.studio import telemetry
    from .test_connectors import Service


@studio_required
class ConvergedJourneyTests(GapCase):
    def test_bulk_native_trace_projects_without_granting_business_authority(self):
        binding = self.bind()
        trace = tid(98765)
        resources = [
            sp(trace, sid(987651), "frontend", "POST /checkout", 0, 400, status=200,
               attrs={"order.id": "ord_0003"}),
            sp(trace, sid(987652), "orders", "create order", 5, 380, parent=sid(987651), status=200),
            sp(trace, sid(987653), "payments", "charge", 20, 300, parent=sid(987652), status=200),
            sp(trace, sid(987654), "inventory", "reserve", 330, 40, parent=sid(987652)),
        ]
        with mock.patch.object(telemetry, "is_postgres", return_value=True):
            self.send(*resources)
        native = self.get(f"/v1/telemetry/traces/{trace}").json()
        self.assertEqual((native["watermark"], len(native["spans"]), native["integrity_verified"]), (4, 4, True))
        self.assertEqual(native["business_outcome"], "unverified")
        self.assertEqual(self.get("/v1/external-executions").json()["items"], [])

        before = self.get("/v1/intelligence/graph").json()
        self.assertFalse(before["projection"]["complete"], "reads do not perform projection")
        self.project()
        graph = self.get("/v1/intelligence/graph").json()
        self.assertTrue(graph["projection"]["complete"])
        edges = {(edge["from"], edge["to"]): edge for edge in graph["edges"]}
        self.assertIn(("frontend", "orders"), edges)
        self.assertIn(("orders", "payments"), edges)

        assurance = self.get(f"/v1/intelligence/traces/{trace}/assurance", params={"binding": binding["id"]}).json()
        self.assertEqual((assurance["observed_application_outcome"], assurance["independent_outcome"]),
                         ("success_claimed", "unverified"))
        self.assertEqual(self.gaps(98765)["gaps"][0]["kind"], "no_independent_outcome")
        plan = self.make_plan(98765)["plan"]
        step = next(item for item in plan["steps"] if item["action"] == "readonly_provider_read")
        plan_id, step_id = plan["plan_id"], step["step_id"]
        before_reads = list(self.object_reads())
        self.assertEqual(self.execute(plan_id, step_id).status_code, 409)
        self.assertEqual(self.object_reads(), before_reads)
        self.assertEqual(self.approve(plan_id, step_id, key=self.viewer_key).status_code, 403)
        self.assertEqual(self.approve(plan_id, step_id).status_code, 200)
        self.assertEqual(self.execute(plan_id, step_id).status_code, 200)
        after = self.get(f"/v1/intelligence/traces/{trace}/assurance", params={"binding": binding["id"]}).json()
        self.assertEqual(after["independent_outcome"], "verified_other_state")
        self.assertEqual(after["discrepancy"], "claimed_success_differs_from_provider_state")
        self.assertEqual(self.gaps(98765)["gaps"], [])
        evidence = self.get(f"/v1/intelligence/traces/{trace}/verification-evidence").json()["items"]
        self.assertEqual((len(evidence), evidence[0]["integrity"]), (1, True))
        self.assertEqual(Service.writes, [], "verification never writes to the provider")
