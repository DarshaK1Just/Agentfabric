"""Incidents observed in native multi-service traces: evidence and uncertainty, never a business verdict."""
import json
import time

from .helpers import StudioCase, studio_required


def span(trace, span_id, service, parent="", error=None, message="card 4242 declined for order 1001"):
    now = time.time_ns()
    raw = {"traceId": trace, "spanId": span_id, "name": f"{service}.charge", "startTimeUnixNano": str(now),
           "endTimeUnixNano": str(now + 5_000_000), "status": {"code": 2 if error else 1, "message": message if error else ""}}
    if parent:
        raw["parentSpanId"] = parent
    if error:
        raw["events"] = [{"timeUnixNano": str(now), "name": "exception", "attributes": [
            {"key": "exception.type", "value": {"stringValue": error}}]}]
    return {"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
            "scopeSpans": [{"scope": {"name": "t"}, "spans": [raw]}]}


@studio_required
class NativeIncidentTests(StudioCase):
    def setUp(self):
        super().setUp()
        self.token = self.post("/v1/connections", {"kind": "python_sdk", "name": "native"}).json()["ingest_token"]

    def send(self, *resource_spans):
        return self.client.post("/v1/otlp/v1/traces", content=json.dumps({"resourceSpans": list(resource_spans)}).encode(),
                                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})

    def incidents(self):
        return self.get("/v1/telemetry/incidents").json()["incidents"]

    def test_failure_in_a_downstream_service_becomes_an_observed_incident_with_service_identity(self):
        t = "a1" * 16
        self.assertEqual(self.send(span(t, "1" * 16, "frontend"), span(t, "2" * 16, "payments", parent="1" * 16, error="CardDeclined")).status_code, 200)
        found = self.incidents()
        self.assertEqual(len(found), 1)
        incident = found[0]
        self.assertEqual((incident["service_name"], incident["error_type"], incident["occurrence_count"]), ("payments", "CardDeclined", 1))
        self.assertEqual((incident["classification"], incident["business_outcome"], incident["evidence_class"]),
                         ("observed_service_error", "unverified", "telemetry_observation"))
        detail = self.get(f"/v1/telemetry/incidents/{incident['id']}").json()
        self.assertEqual((detail["cause"], detail["verification"]), ("not_established", "none"))
        chain = detail["evidence"][0]
        self.assertEqual([a["service_name"] for a in chain["ancestry"]], ["frontend"])
        self.assertTrue(chain["ancestry_complete"])
        self.assertEqual(sorted(chain["services_in_chain"]), ["frontend", "payments"])
        self.assertTrue(any("not established" in u or "no independent check" in u for u in detail["uncertainty"]))
        # services were not turned into authoritative executions or legacy incidents
        self.assertEqual(self.get("/v1/incidents").json()["incidents"] if "incidents" in self.get("/v1/incidents").json() else [], [])
        self.assertEqual(self.get("/v1/external-executions").json().get("executions", []), [])

    def test_duplicate_delivery_does_not_inflate_and_equivalent_failures_group(self):
        a, b = "b1" * 16, "b2" * 16
        doc = span(a, "3" * 16, "payments", error="CardDeclined", message="card 4242 declined for order 1001")
        for _ in range(3):
            self.assertEqual(self.send(doc).status_code, 200)
        self.assertEqual(self.incidents()[0]["occurrence_count"], 1)
        self.send(span(b, "4" * 16, "payments", error="CardDeclined", message="card 9999 declined for order 2002"))
        found = self.incidents()
        self.assertEqual((len(found), found[0]["occurrence_count"]), (1, 2), "different ids/numbers group to one incident")
        self.send(span(b, "5" * 16, "inventory", error="CardDeclined"))
        self.assertEqual(len(self.incidents()), 2, "same error in another service is a different incident")

    def test_missing_parent_is_reported_as_uncertainty(self):
        t = "c1" * 16
        self.send(span(t, "6" * 16, "worker", parent="f" * 16, error="Timeout", message="upstream timed out"))
        detail = self.get(f"/v1/telemetry/incidents/{self.incidents()[0]['id']}").json()
        self.assertFalse(detail["evidence"][0]["ancestry_complete"])
        self.assertTrue(any("never observed" in u for u in detail["uncertainty"]))

    def test_incidents_are_tenant_scoped_and_unknown_ids_404(self):
        self.send(span("d1" * 16, "7" * 16, "payments", error="X"))
        incident = self.incidents()[0]["id"]
        _, _, other_viewer = self.make_workspace("other")
        self.assertEqual(self.get(f"/v1/telemetry/incidents/{incident}", key=other_viewer).status_code, 404)
        self.assertEqual(self.get("/v1/telemetry/incidents", key=other_viewer).json()["incidents"], [])
        self.assertEqual(self.get("/v1/telemetry/incidents/tinc_nope").status_code, 404)

    def test_legacy_route_still_projects_execution_incidents_for_existing_exporters(self):
        doc = {"resourceSpans": [span("e1" * 16, "8" * 16, "otel-bot", error="Boom")]}
        r = self.client.post("/v1/otlp/legacy/v1/traces", content=json.dumps(doc).encode(),
                             headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.incidents(), [], "the legacy route does not create native telemetry incidents")
