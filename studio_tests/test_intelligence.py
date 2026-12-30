"""Evidence relationship model, diagnosis, change impact, assurance and optimization over native observations."""
import json

from .helpers import StudioCase, has_module, secrets_required, studio_required
from .test_connectors import TOKEN, Servers, Service, manifest

if has_module("fastapi"):
    from agentfabric.studio import intelligence
    from agentfabric.studio.auth import create_key
    from agentfabric.studio.vault import generate_key

T0 = 1_800_000_000 * 10**9


def sp(trace, span_id, service, name, start_ms, dur_ms, parent="", error=None, status=None, version="v1", attrs=None, message=""):
    start = T0 + start_ms * 10**6
    attributes = [{"key": k, "value": {"stringValue": str(v)}} for k, v in (attrs or {}).items()]
    if status is not None:
        attributes.append({"key": "http.response.status_code", "value": {"stringValue": str(status)}})
    raw = {"traceId": trace, "spanId": span_id, "name": name, "startTimeUnixNano": str(start), "endTimeUnixNano": str(start + dur_ms * 10**6),
           "status": {"code": 2 if error else 1, "message": message}, "attributes": attributes}
    if parent:
        raw["parentSpanId"] = parent
    if error:
        raw["events"] = [{"timeUnixNano": str(start), "name": "exception", "attributes": [
            {"key": "exception.type", "value": {"stringValue": error}}, {"key": "exception.message", "value": {"stringValue": message}}]}]
    return {"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}},
                                        {"key": "service.version", "value": {"stringValue": version}}]},
            "scopeSpans": [{"scope": {"name": "t"}, "spans": [raw]}]}


def tid(n):
    return f"{n:032x}"


def sid(n):
    return f"{n:016x}"


@studio_required
class IntelligenceCase(StudioCase):
    def setUp(self):
        super().setUp()
        self.token = self.post("/v1/connections", {"kind": "python_sdk", "name": "native"}).json()["ingest_token"]

    def send(self, *resource_spans):
        r = self.client.post("/v1/otlp/v1/traces", content=json.dumps({"resourceSpans": list(resource_spans)}).encode(),
                             headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 200, r.text)

    def project(self):
        r = self.post("/v1/intelligence/project")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["complete"])

    def investigate(self, trace):
        r = self.get(f"/v1/intelligence/traces/{tid(trace)}/investigation")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def checkout(self, n, *, store_error=None, store_status=None, message="", version="v1", gateway_version="v1", start_ms=0):
        """frontend -> orders -> payments (+ inventory): a real multi-service call tree."""
        t = tid(n)
        base = n * 100
        self.send(sp(t, sid(base + 1), "frontend", "POST /checkout", start_ms, 400, status=500 if store_error else 200, error="UpstreamFailure" if store_error else None),
                  sp(t, sid(base + 2), "orders", "create order", start_ms + 5, 380, parent=sid(base + 1), version=version, status=500 if store_error else 200,
                     error="UpstreamFailure" if store_error else None),
                  sp(t, sid(base + 3), "payments", "charge card", start_ms + 20, 300, parent=sid(base + 2), version=gateway_version, status=store_status or 200,
                     error=store_error, message=message),
                  sp(t, sid(base + 4), "inventory", "reserve", start_ms + 330, 40, parent=sid(base + 2)))


class ProjectionTests(IntelligenceCase):
    def test_graph_has_dependency_edges_models_tools_and_versions_and_counts_each_span_once(self):
        self.checkout(1)
        self.checkout(2, store_error="ConnectionReset", store_status=503)
        self.send(sp(tid(3), sid(301), "agent", "plan", 0, 900, attrs={"gen_ai.request.model": "model-a", "gen_ai.usage.input_tokens": 100, "gen_ai.usage.output_tokens": 20}),
                  sp(tid(3), sid(302), "agent", "use tool", 100, 50, parent=sid(301), attrs={"gen_ai.tool.name": "search", "db.system": "postgresql"}))
        self.project()
        first = self.get("/v1/intelligence/graph").json()
        self.project()
        again = self.get("/v1/intelligence/graph").json()
        self.assertEqual((first["projection"]["complete"], again), (True, first), "projecting again with nothing pending changes nothing")
        edges = {(e["from"], e["to"]): e for e in first["edges"]}
        self.assertEqual({k: (v["calls"], v["errors"]) for k, v in edges.items()},
                         {("frontend", "orders"): (2, 1), ("orders", "payments"): (2, 1), ("orders", "inventory"): (2, 0)})
        kinds = {(e["kind"], e["name"]): e for e in first["entities"]}
        self.assertEqual(kinds[("model", "model-a")]["input_tokens"], 100)
        self.assertIn(("tool", "search"), kinds)
        self.assertIn(("dependency", "postgresql"), kinds)
        self.assertEqual(kinds[("service", "payments")]["spans"], 2)
        self.assertEqual(kinds[("service", "payments")]["errors"], 1)

    def test_a_child_exported_before_its_parent_still_yields_its_edge_exactly_once(self):
        t = tid(9)
        self.send(sp(t, sid(902), "worker", "job", 10, 50, parent=sid(901)))
        self.project()  # projected while the parent is missing: parked, not lost
        self.send(sp(t, sid(901), "api", "request", 0, 100))
        self.project()
        edges = self.get("/v1/intelligence/graph").json()["edges"]
        self.assertEqual([(e["from"], e["to"], e["calls"]) for e in edges], [("api", "worker", 1)])
        self.project()
        self.assertEqual(self.get("/v1/intelligence/graph").json()["edges"][0]["calls"], 1)

    def test_tenants_do_not_see_each_others_model(self):
        self.checkout(1)
        self.project()
        _, _, other_viewer = self.make_workspace("other-tenant")
        graph = self.get("/v1/intelligence/graph", key=other_viewer).json()
        self.assertEqual((graph["entities"], graph["edges"]), ([], []))


class DiagnosisTests(IntelligenceCase):
    def top(self, trace):
        return self.investigate(trace)["hypotheses"]

    def test_credential_policy_rate_limit_and_dependency_failures_are_classified_with_evidence(self):
        cases = {11: ("CredentialExpired", 401, "token expired", "configuration_or_credential"),
                 12: ("PolicyDenied", 403, "anomalous request rejected", "policy_or_authorization"),
                 13: ("RateLimited", 429, "slow down", "tool_or_provider_failure"),
                 14: ("ConnectionReset", 503, "peer reset", "infrastructure_or_resource"),
                 15: ("SchemaDrift", 500, "field renamed", "schema_or_config_change")}
        for n, (error, status, message, _) in cases.items():
            self.checkout(n, store_error=error, store_status=status, message=message)
        for n, (_, _, _, category) in cases.items():
            result = self.investigate(n)
            best = result["hypotheses"][0]
            self.assertEqual((best["category"], best["origin_service"]), (category, "payments"), (n, result["hypotheses"][:2]))
            self.assertEqual(result["error_origins"][0]["service"], "payments")
            self.assertEqual((result["verdict"], result["business_outcome"], result["cause"]), ("failure_observed", "unverified", "not_established"))
            self.assertTrue(best["evidence"] and best["alternatives"] and best["next_steps"] and best["confidence"] in ("high", "medium", "low"))
            self.assertTrue(any("propagating" in e["fact"] for e in best["evidence"]), "ancestor errors are cited as supporting evidence")

    def test_healthy_trace_makes_no_causal_claim_and_says_the_outcome_is_unverified(self):
        self.checkout(20)
        result = self.investigate(20)
        self.assertEqual((result["verdict"], result["hypotheses"], result["error_origins"]), ("no_failure_observed", [], []))
        self.assertTrue(any("unverified" in u for u in result["uncertainty"]))

    def test_masked_failure_missing_parent_and_clock_contradiction_are_reported(self):
        t = tid(21)
        self.send(sp(t, sid(2101), "frontend", "GET /", 0, 300, status=200),
                  sp(t, sid(2102), "payments", "charge", 10, 100, parent=sid(2101), error="Timeout", status=504, message="upstream timed out"))
        masked = self.investigate(21)
        self.assertIn("masked_failure", [c["kind"] for c in masked["contradictions"]])
        self.assertIn("partial_or_inconsistent_outcome", [h["category"] for h in masked["hypotheses"]])
        t2 = tid(22)
        self.send(sp(t2, sid(2201), "worker", "job", 0, 50, parent=sid(2299)))
        orphan = self.investigate(22)
        self.assertEqual(orphan["verdict"], "incomplete_telemetry")
        self.assertEqual(orphan["hypotheses"][0]["category"], "missing_or_contradictory_telemetry")
        t3 = tid(23)
        self.send(sp(t3, sid(2301), "a", "root", 1000, 100), sp(t3, sid(2302), "b", "child", 400, 100, parent=sid(2301)))
        skew = self.investigate(23)
        self.assertIn("child_outside_parent_window", [c["kind"] for c in skew["contradictions"]])

    def test_queue_delay_is_flagged_only_against_the_workspaces_own_baseline(self):
        for i in range(40):
            t = tid(100 + i)
            self.send(sp(t, sid(10000 + i), "api", "request", i * 10, 50, attrs={"queue.wait_ms": 2 + i % 5}))
        self.send(sp(tid(200), sid(20000), "api", "request", 0, 900, attrs={"queue.wait_ms": 700}))
        result = self.investigate(200)
        self.assertEqual(result["hypotheses"][0]["category"], "infrastructure_bottleneck")
        self.assertIn("median", result["hypotheses"][0]["evidence"][0]["fact"])
        self.assertEqual(self.investigate(101)["hypotheses"], [], "an ordinary request is not flagged")

    def test_unknown_trace_is_404_and_investigation_never_changes_evidence(self):
        self.assertEqual(self.get(f"/v1/intelligence/traces/{tid(999)}/investigation").status_code, 404)
        self.assertEqual(self.get(f"/v1/intelligence/traces/{tid(999)}/verification-evidence").status_code, 404, "never an empty 200 for a trace the caller cannot see")
        self.checkout(30, store_error="Timeout", store_status=504)
        before = self.get(f"/v1/telemetry/traces/{tid(30)}").json()
        self.investigate(30)
        after = self.get(f"/v1/telemetry/traces/{tid(30)}").json()
        self.assertEqual((before["watermark"], after["watermark"], after["integrity_verified"]), (4, 4, True))


@secrets_required
class AssuranceTests(IntelligenceCase):
    """AF-M4-02: an independent outcome needs an explicit binding to current authority and a recorded read; completeness is separate."""
    connector_allow_private = True
    secret_keys = "k1:" + (generate_key() if has_module("cryptography") else "")

    def setUp(self):
        super().setUp()
        from agentfabric.studio import vault as V
        self.svc = Servers()
        self.addCleanup(self.svc.close)
        self.vault = V.Vault(V.parse_keys(self.secret_keys))
        _, self.admin = create_key(self.conn, self.workspace, "operator", "secrets-admin", permissions=["secrets"])
        self.post("/v1/connectors/catalog/import", {"entries": [manifest()]}, key=self.admin)
        cx = self.post("/v1/connectors", {"entry_id": "acme.orders", "name": "ledger", "base_url": self.svc.url, "credential": TOKEN,
                                          "expected_account": "acct_alpha", "expected_environment": "test"}, key=self.admin).json()
        self.cid = cx["id"]
        self.post(f"/v1/connectors/{self.cid}/pull", key=self.admin)
        self.post(f"/v1/connectors/{self.cid}/grant", {"level": "L2"}, key=self.admin)
        self.post(f"/v1/connectors/{self.cid}/verify", key=self.admin)
        self.post(f"/v1/connectors/{self.cid}/grant", {"level": "L3"}, key=self.admin)
        self.binding = self.bind()

    def bind(self, **over):
        body = {"name": "orders-paid", "connector_id": self.cid, "object": "order", "id_attribute": "order.id", "field": "status", "expected": "paid", **over}
        r = self.post("/v1/intelligence/bindings", body)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def record(self, trace, binding=None, identifier=None):
        """What an approved verification step does: one read-only read through the binding, recorded as evidence."""
        from agentfabric.connectors.kit import EgressPolicy
        from agentfabric.studio import connectors as cxm
        from agentfabric.studio import verification as vf
        providers = cxm.verifier_providers(self.conn, self.workspace, vault=self.vault, policy=EgressPolicy(allow_private=True))
        row = vf.get_binding_row(self.conn, self.workspace, (binding or self.binding)["id"])
        head = self.get(f"/v1/telemetry/traces/{tid(trace)}").json()
        return vf.read_and_record(self.conn, self.workspace, row, tid(trace), head["watermark"], identifier or "ord_0001", providers)

    def assure(self, trace, binding="default"):
        q = {} if binding is None else {"binding": (self.binding["id"] if binding == "default" else binding)}
        r = self.get(f"/v1/intelligence/traces/{tid(trace)}/assurance", params=q)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def ok_trace(self, n, order, status=200, **kw):
        self.send(sp(tid(n), sid(n * 10 + 1), "frontend", "POST /pay", 0, 100, status=status, attrs={"order.id": order}, **kw))

    def test_without_a_named_binding_nothing_independent_is_established(self):
        self.ok_trace(700, "ord_0001")
        out = self.assure(700, binding=None)
        self.assertEqual((out["independent_outcome"], out["reason"], out["bindings_available"]), ("unverified", "binding_required", [self.binding["id"]]))
        self.assertEqual(out["observed_application_outcome"], "success_claimed")
        self.assertFalse(out["evidence_completeness"]["proven_complete"])

    def test_a_binding_alone_is_not_verification_a_recorded_read_is(self):
        self.ok_trace(701, "ord_0001")
        out = self.assure(701)
        self.assertEqual((out["independent_outcome"], out["reason"]), ("unverified", "no_verification_performed"))
        self.record(701)
        out = self.assure(701)
        self.assertEqual((out["independent_outcome"], out["discrepancy"], out["repeat_guidance"]), ("verified_success", None, "do_not_repeat_until_resolved"))
        self.assertIsNotNone(out["verification_evidence_id"])
        self.assertEqual(Service.writes, [], "no operation was ever sent to the provider")

    def test_success_claim_contradicted_or_unconfirmed_by_recorded_reads(self):
        self.ok_trace(702, "ord_0003")
        self.record(702, identifier="ord_0003")  # refunded in the independent service
        bad = self.assure(702)
        self.assertEqual((bad["observed_application_outcome"], bad["independent_outcome"], bad["discrepancy"], bad["provider_value"]),
                         ("success_claimed", "verified_other_state", "claimed_success_differs_from_provider_state", "refunded"))
        self.ok_trace(703, "ord_9999")
        self.record(703, identifier="ord_9999")
        self.assertEqual(self.assure(703)["independent_outcome"], "verified_absent")
        self.send(sp(tid(704), sid(70401), "frontend", "POST /pay", 0, 100, status=504, error="Timeout", attrs={"order.id": "ord_0001"}))
        self.record(704)
        self.assertEqual(self.assure(704)["discrepancy"], "failure_reported_but_effect_present")

    def charge_trace(self, n, **attrs):
        self.send(sp(tid(n), sid(n * 10 + 1), "agent", "refund customer", 0, 100, status=200, attrs={"order.id": "ord_0001", **attrs}))

    def provider_record(self, **fields):
        from unittest import mock
        from . import test_connectors
        patched = mock.patch.dict(next(o for o in test_connectors.ORDERS if o["id"] == "ord_0001"), {"status": "paid", **fields})
        patched.start()
        self.addCleanup(patched.stop)

    def test_a_real_but_unrelated_object_is_not_accepted_as_proof(self):
        """Found by attacking our own check: an old charge of another customer has the right status, and used to count as success."""
        strict = self.bind(name="orders-matched", match_fields={"amount": "refund.amount", "customer": "customer.id"}, created_field="created")
        self.provider_record(amount=1, customer="cus_somebody_else", created="2020-01-01T00:00:00Z")
        self.charge_trace(730, **{"refund.amount": 4200, "customer.id": "cus_7"})
        evidence = self.record(730, binding=strict)
        self.assertEqual((evidence["state_value"], evidence["classification"], evidence["match"]["different"]),
                         ("paid", "different_object", ["amount", "customer", "created"]))
        out = self.assure(730, binding=strict["id"])
        self.assertEqual((out["independent_outcome"], out["discrepancy"], out["repeat_guidance"]),
                         ("verified_different_object", "claimed_success_refers_to_a_different_object", "do_not_repeat_until_resolved"))

    def test_the_right_object_is_accepted_and_a_missing_field_is_unknown_not_success(self):
        strict = self.bind(name="orders-matched", match_fields={"amount": "refund.amount"}, created_field="created")
        self.provider_record(amount="4200.00", created=T0 // 10**9 + 1)
        self.charge_trace(731, **{"refund.amount": 4200})
        self.assertEqual(self.record(731, binding=strict)["classification"], "success")
        self.assertEqual(self.assure(731, binding=strict["id"])["independent_outcome"], "verified_success")
        self.charge_trace(732)
        evidence = self.record(732, binding=strict)
        self.assertEqual((evidence["classification"], evidence["match"]["missing"]), ("unknown", ["amount"]))
        self.assertEqual(self.assure(732, binding=strict["id"])["independent_outcome"], "unconfirmed_at_provider")

    def test_a_binding_that_compares_only_the_state_says_so(self):
        self.ok_trace(733, "ord_0001")
        self.record(733)
        self.assertTrue(any("Only the object's state was compared" in u for u in self.assure(733)["uncertainty"]))

    def forge(self, evidence_id, **changes):
        """What someone with write access to the database can do: change the row and recompute its public checksum."""
        from agentfabric.studio import verification as vf
        from agentfabric.studio.util import sha256_json
        for column, value in changes.items():
            self.conn.execute(f"UPDATE verification_evidence SET {column}=? WHERE id=?", (value, evidence_id))
        row = self.conn.execute("SELECT * FROM verification_evidence WHERE id=?", (evidence_id,)).fetchone()
        self.conn.execute("UPDATE verification_evidence SET evidence_hash=? WHERE id=?", (sha256_json(vf._body(row)), evidence_id))

    def test_forged_evidence_is_rejected_when_a_key_is_set_and_never_called_sealed_without_one(self):
        import os
        from unittest import mock
        self.ok_trace(734, "ord_9999")
        forged = {"status": "ok", "state_value": "paid", "classification": "success"}
        with mock.patch.dict(os.environ, {"AGENTFABRIC_EVIDENCE_KEY": "k" * 32}):
            evidence = self.record(734, identifier="ord_9999")
            self.assertEqual((evidence["integrity"], evidence["integrity_kind"], evidence["classification"]), (True, "sealed", "absent"))
            self.forge(evidence["id"], **forged)
            out = self.assure(734)
            self.assertEqual((out["independent_outcome"], out["reason"]), ("unverified", "verification_evidence_failed_integrity_check"))
            self.forge(evidence["id"], seal=None)
            self.assertEqual(self.assure(734)["reason"], "verification_evidence_failed_integrity_check", "removing the seal is not a way around it")
        self.assertTrue(any("not deliberate changes" in u for u in self.assure(734)["uncertainty"]))

    def test_evidence_written_before_migration_24_keeps_a_valid_checksum(self):
        from agentfabric.studio.util import sha256_json
        self.ok_trace(735, "ord_0001")
        row = dict(self.conn.execute("SELECT * FROM verification_evidence WHERE id=?", (self.record(735)["id"],)).fetchone())
        old = {"workspace": row["workspace_id"], "trace": row["trace_id"], "watermark": row["trace_watermark"], "binding": row["binding_id"],
               "connector": row["connector_id"], "fingerprint": row["connector_fingerprint"], "account": row["provider_account"],
               "environment": row["provider_environment"], "object": row["object"], "identifier": row["identifier"], "status": row["status"],
               "state": row["state_value"], "class": row["classification"], "reason": row["reason"], "at": row["observed_at"]}
        self.conn.execute("UPDATE verification_evidence SET match_result=NULL, evidence_hash=? WHERE id=?", (sha256_json(old), row["id"]))
        self.assertEqual(self.assure(735)["independent_outcome"], "verified_success")

    def test_an_incomplete_trace_never_establishes_a_successful_application_outcome(self):
        t = tid(710)
        self.send(sp(t, sid(71002), "worker", "job", 5, 50, parent=sid(71001), attrs={"order.id": "ord_0003"}))  # root never arrived
        self.record(710, identifier="ord_0003")
        out = self.assure(710)
        self.assertEqual(out["observed_application_outcome"], "indeterminate")
        self.assertIn("no_root_span_observed", out["evidence_completeness"]["reasons"])
        self.assertEqual(out["evidence_completeness"]["state"], "gaps_observed")
        self.assertEqual((out["independent_outcome"], out["discrepancy"]), ("verified_other_state", None),
                         "the provider state is shown, but no success/failure verdict is drawn from an incomplete trace")
        self.assertTrue(any("indeterminate" in u for u in out["uncertainty"]))

    def test_a_trace_longer_than_the_analysis_limit_is_indeterminate_not_successful(self):
        from unittest import mock
        self.send(sp(tid(711), sid(71101), "frontend", "POST /pay", 0, 100, status=200, attrs={"order.id": "ord_0001"}),
                  *[sp(tid(711), sid(71110 + k), "frontend", f"step {k}", 5 + k, 1, parent=sid(71101)) for k in range(6)])
        with mock.patch.object(intelligence, "MAX_TRACE_SPANS", 3):
            out = self.assure(711)
        self.assertEqual(out["observed_application_outcome"], "indeterminate")
        self.assertIn("analysis_truncated_at_span_limit", out["evidence_completeness"]["reasons"])

    def test_a_changed_connector_stops_supporting_the_binding_and_old_reads(self):
        self.ok_trace(720, "ord_0001")
        self.record(720)
        self.assertEqual(self.assure(720)["independent_outcome"], "verified_success")
        self.client.patch(f"/v1/connectors/{self.cid}", json={"expected_environment": "live"}, headers={"Authorization": f"Bearer {self.admin}"})
        out = self.assure(720)
        self.assertEqual((out["independent_outcome"], out["reason"], out["authority_current"]), ("unverified", "binding_not_valid", False))
        listed = self.get("/v1/intelligence/bindings").json()["items"][0]
        self.assertFalse(listed["valid"])
        from agentfabric.studio import verification as vf
        with self.assertRaises(vf.VerificationError) as caught:
            self.record(720)
        self.assertEqual(caught.exception.code, "binding_not_valid")
        self.assertEqual(len(self.get(f"/v1/intelligence/traces/{tid(720)}/verification-evidence").json()["items"]), 1, "a refused read records nothing")

    def test_even_after_reverification_an_old_binding_and_old_reads_do_not_silently_revive(self):
        self.ok_trace(721, "ord_0001")
        self.record(721)
        self.client.patch(f"/v1/connectors/{self.cid}", json={"expected_environment": "test", "credential": TOKEN}, headers={"Authorization": f"Bearer {self.admin}"})
        for step, body in (("pull", None), ("verify", None)):
            self.post(f"/v1/connectors/{self.cid}/{step}", body, key=self.admin)
        self.post(f"/v1/connectors/{self.cid}/grant", {"level": "L2"}, key=self.admin)
        self.post(f"/v1/connectors/{self.cid}/grant", {"level": "L3"}, key=self.admin)
        out = self.assure(721)
        self.assertEqual((out["independent_outcome"], out["reason"]), ("unverified", "binding_not_valid"))
        again = self.post("/v1/intelligence/bindings", {"name": "orders-paid-2", "connector_id": self.cid, "object": "order", "id_attribute": "order.id",
                                                         "field": "status", "expected": "paid"})
        self.assertEqual(again.status_code, 201, "a new, explicit binding is the way back")

    def test_observation_only_or_unverified_connectors_cannot_back_a_binding(self):
        self.post("/v1/connectors/catalog/import", {"entries": [manifest(id="acme.other")]}, key=self.admin)
        other = self.post("/v1/connectors", {"entry_id": "acme.other", "name": "observer", "base_url": self.svc.url, "credential": TOKEN}, key=self.admin).json()
        self.post(f"/v1/connectors/{other['id']}/pull", key=self.admin)
        self.post(f"/v1/connectors/{other['id']}/grant", {"level": "L2"}, key=self.admin)
        r = self.post("/v1/intelligence/bindings", {"name": "observer-paid", "connector_id": other["id"], "object": "order", "id_attribute": "order.id",
                                                     "field": "status", "expected": "paid"})
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "connector_not_authorized_for_verification"))
        r = self.post("/v1/intelligence/bindings", {"name": "bad-object", "connector_id": self.cid, "object": "customer", "id_attribute": "x", "field": "status", "expected": "paid"})
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "object_not_declared"))

    def test_bindings_and_evidence_are_tenant_scoped_and_operator_gated(self):
        self.ok_trace(730, "ord_0001")
        self.record(730)
        _, other_op, other_viewer = self.make_workspace("other-tenant")
        self.assertEqual(self.get("/v1/intelligence/bindings", key=other_viewer).json()["items"], [])
        self.assertEqual(self.get(f"/v1/intelligence/traces/{tid(730)}/assurance?binding={self.binding['id']}", key=other_viewer).status_code, 404)
        self.assertIn(self.post("/v1/intelligence/bindings", {"name": "v", "connector_id": self.cid, "object": "order", "id_attribute": "x", "field": "status",
                                                              "expected": "paid"}, key=other_viewer).status_code, (401, 403))
        self.assertEqual(self.client.delete(f"/v1/intelligence/bindings/{self.binding['id']}", headers={"Authorization": f"Bearer {other_op}"}).status_code, 404)

    def test_tampered_verification_evidence_is_detected_and_not_used(self):
        self.ok_trace(731, "ord_0001")
        self.record(731)
        self.conn.execute("UPDATE verification_evidence SET state_value='paid', classification='success' WHERE trace_id=?", (tid(731),))
        self.conn.execute("UPDATE verification_evidence SET evidence_hash='0' WHERE trace_id=?", (tid(731),))
        out = self.assure(731)
        self.assertEqual((out["independent_outcome"], out["reason"]), ("unverified", "verification_evidence_failed_integrity_check"))

    def test_an_unavailable_provider_yields_unverified_with_the_reason(self):
        self.ok_trace(732, "ord_0001")
        self.svc.close()
        self.record(732)
        out = self.assure(732)
        self.assertEqual(out["independent_outcome"], "unverified")
        self.assertTrue(out["reason"])


class OptimizationTests(IntelligenceCase):
    def test_sequential_independent_calls_and_retry_storms_yield_assumption_labelled_recommendations(self):
        for i in range(6):
            t = tid(800 + i)
            b = 8000 + i * 10
            self.send(sp(t, sid(b + 1), "gateway", "handle", 0, 1000),
                      sp(t, sid(b + 2), "profile", "load profile", 10, 300, parent=sid(b + 1)),
                      sp(t, sid(b + 3), "pricing", "load prices", 320, 300, parent=sid(b + 1)),
                      sp(t, sid(b + 4), "search", "load recs", 630, 300, parent=sid(b + 1)))
        t = tid(850)
        self.send(sp(t, sid(85001), "gateway", "handle", 0, 900),
                  *[sp(t, sid(85010 + k), "payments", "charge", 10 + k * 100, 80, parent=sid(85001), error="Timeout" if k < 2 else None, status=504 if k < 2 else 200) for k in range(3)])
        self.project()
        result = self.get("/v1/intelligence/optimization").json()
        kinds = {r["kind"]: r for r in result["recommendations"]}
        parallel = kinds["parallelization_candidate"]
        self.assertEqual(parallel["estimated_effect"]["upper_bound_ms_saved"], 600.0)
        self.assertIn("children are independent", parallel["estimated_effect"]["assumptions"])
        self.assertIn("retry_pattern", kinds)
        for rec in result["recommendations"]:
            self.assertIs(rec["auto_apply"], False)
            self.assertIn("controlled environment", rec["before_adoption"])


class ProjectionOwnershipTests(IntelligenceCase):
    """AF-M4-01: two projection runs that selected the same pending traces must not both count them."""

    def counts(self):
        graph = self.get("/v1/intelligence/graph").json()
        return ({(e["kind"], e["name"]): (e["spans"], e["errors"], e["input_tokens"]) for e in graph["entities"]},
                {(e["from"], e["to"]): (e["calls"], e["errors"]) for e in graph["edges"]},
                {(v["service"], v["version"]): (v["spans"], v["errors"]) for v in graph["service_versions"]})

    def seed(self):
        for n in range(1, 7):
            self.checkout(n, store_error="Timeout" if n % 2 else None, store_status=504 if n % 2 else None)
        self.send(sp(tid(50), sid(5001), "agent", "plan", 0, 500, attrs={"gen_ai.request.model": "model-a", "gen_ai.usage.input_tokens": 100,
                                                                         "gen_ai.usage.output_tokens": 10}))

    def reference(self):
        """What exactly one projection of the same data produces, in a separate workspace."""
        self.seed()
        self.post("/v1/intelligence/project")
        return self.counts()

    def test_overlapping_projection_runs_count_every_span_exactly_once(self):
        import threading
        from unittest import mock
        from agentfabric.studio import intel_projection as ip
        from agentfabric.studio.db import open_db
        expected = self.reference()
        # a second workspace holds the same data; two runs there select the same pending traces and then race to write them
        ws2, op2, _ = self.make_workspace("racers")
        token2 = self.client.post("/v1/connections", json={"kind": "python_sdk", "name": "n"}, headers={"Authorization": f"Bearer {op2}"}).json()["ingest_token"]
        for n in range(1, 7):
            t = tid(n)
            base = n * 100
            doc = {"resourceSpans": [
                sp(t, sid(base + 1), "frontend", "POST /checkout", 0, 400, status=500 if n % 2 else 200, error="UpstreamFailure" if n % 2 else None),
                sp(t, sid(base + 2), "orders", "create order", 5, 380, parent=sid(base + 1), status=500 if n % 2 else 200, error="UpstreamFailure" if n % 2 else None),
                sp(t, sid(base + 3), "payments", "charge card", 20, 300, parent=sid(base + 2), status=504 if n % 2 else 200, error="Timeout" if n % 2 else None),
                sp(t, sid(base + 4), "inventory", "reserve", 330, 40, parent=sid(base + 2))]}
            self.client.post("/v1/otlp/v1/traces", content=json.dumps(doc).encode(), headers={"Authorization": f"Bearer {token2}", "Content-Type": "application/json"})
        doc = {"resourceSpans": [sp(tid(50), sid(5001), "agent", "plan", 0, 500, attrs={"gen_ai.request.model": "model-a", "gen_ai.usage.input_tokens": 100, "gen_ai.usage.output_tokens": 10})]}
        self.client.post("/v1/otlp/v1/traces", content=json.dumps(doc).encode(), headers={"Authorization": f"Bearer {token2}", "Content-Type": "application/json"})

        barrier, real, local = threading.Barrier(2, timeout=20), ip._project_trace, threading.local()

        def gated(*args, **kwargs):
            if not getattr(local, "waited", False):  # both runs have selected their pending set before either writes
                local.waited = True
                barrier.wait()
            return real(*args, **kwargs)

        results, errors = [], []

        def run():
            conn = open_db(self.settings)
            try:
                results.append(ip.project(conn, ws2))
            except Exception as exc:  # pragma: no cover - reported by the assertion below
                errors.append(repr(exc))
            finally:
                conn.close()

        with mock.patch.object(ip, "_project_trace", gated):
            threads = [threading.Thread(target=run) for _ in range(2)]
            [t.start() for t in threads]
            [t.join(60) for t in threads]
        self.assertEqual(errors, [])
        graph = {"entities": {}, "edges": {}, "versions": {}}
        verify_conn = open_db(self.settings)
        for r in verify_conn.execute("SELECT kind,name,spans,errors,input_tokens FROM intel_entities WHERE workspace_id=?", (ws2,)).fetchall():
            graph["entities"][(r["kind"], r["name"])] = (r["spans"], r["errors"], r["input_tokens"])
        for r in verify_conn.execute("SELECT src,dst,calls,errors FROM intel_edges WHERE workspace_id=?", (ws2,)).fetchall():
            graph["edges"][(r["src"], r["dst"])] = (r["calls"], r["errors"])
        for r in verify_conn.execute("SELECT service,version,spans,errors FROM intel_service_versions WHERE workspace_id=?", (ws2,)).fetchall():
            graph["versions"][(r["service"], r["version"])] = (r["spans"], r["errors"])
        verify_conn.close()
        self.assertEqual((graph["entities"], graph["edges"], graph["versions"]), expected,
                         "overlapping runs must produce exactly what one run produces")
        marks = verify_conn = open_db(self.settings)
        rows = marks.execute("SELECT trace_id, projected_seq FROM intel_checkpoint WHERE workspace_id=?", (ws2,)).fetchall()
        self.assertEqual(len(rows), 7)
        marks.close()

    def test_checkpoints_only_move_forward_and_a_stale_range_is_skipped(self):
        from agentfabric.studio import intel_projection as ip
        from agentfabric.studio.db import open_db
        self.checkout(1)
        ws = self.workspace
        conn = open_db(self.settings)
        ip.project(conn, ws)
        before = self.counts()
        trace = tid(1)
        ip._project_trace(conn, ws, trace, 0, 4, "2026-01-01T00:00:00Z")  # a stale caller replays an already projected range
        self.assertEqual(self.counts(), before, "replaying a projected range changes nothing")
        row = conn.execute("SELECT projected_seq FROM intel_checkpoint WHERE workspace_id=? AND trace_id=?", (ws, trace)).fetchone()
        self.assertEqual(row["projected_seq"], 4)
        conn.close()

    def test_reads_do_not_run_projection_and_report_how_stale_they_are(self):
        self.checkout(1)
        graph = self.get("/v1/intelligence/graph").json()
        self.assertEqual((graph["entities"], graph["projection"]["complete"], graph["projection"]["traces_remaining"]), ([], False, 1),
                         "an ordinary read neither projects nor pretends the model is current")
        done = self.post("/v1/intelligence/project").json()
        self.assertEqual((done["complete"], done["projected_spans"]), (True, 4))
        self.assertTrue(self.get("/v1/intelligence/graph").json()["entities"])
        self.assertEqual(self.get(f"/v1/intelligence/traces/{tid(1)}/investigation").status_code, 200,
                         "investigation reads stored spans and needs no projection")

    def test_projection_is_operator_only(self):
        _, _, viewer = self.make_workspace("viewers")
        self.assertIn(self.post("/v1/intelligence/project", key=viewer).status_code, (401, 403))


class ChangeImpactCorrectnessTests(IntelligenceCase):
    """AF-M4-03: observational signals are not causal findings, and the unit of analysis is the trace, not the span."""

    def root(self, n, *, version, route, fail, start_ms, extra_services=None):
        """frontend -> payments(version). A failing trace has FIVE correlated error spans (propagation), a passing one none."""
        t, base = tid(n), n * 100
        spans = [sp(t, sid(base + 1), "frontend", route, start_ms, 400, status=500 if fail else 200, error="UpstreamFailure" if fail else None, **(extra_services or {})),
                 sp(t, sid(base + 2), "payments", "charge", start_ms + 10, 300, parent=sid(base + 1), version=version, status=500 if fail else 200,
                    error="Timeout" if fail else None)]
        if fail:
            for k in range(3):
                spans.append(sp(t, sid(base + 3 + k), "payments", f"retry {k}", start_ms + 20 + k, 50, parent=sid(base + 2), version=version, status=500, error="Timeout"))
        self.send(*spans)

    def change(self, service="payments"):
        self.project()
        result = self.get(f"/v1/intelligence/changes?service={service}").json()
        return result["changes"][0]

    def test_the_unit_is_the_trace_so_correlated_error_spans_are_not_counted_as_independent_evidence(self):
        for i in range(40):
            self.root(1000 + i, version="v1", route="POST /pay", fail=False, start_ms=i * 100)
        for i in range(40):  # 10 of 40 traces fail, each with 5 error spans: 50 error spans against 10 failing traces
            self.root(2000 + i, version="v2", route="POST /pay", fail=i < 10, start_ms=100_000 + i * 100)
        observed = self.change()["observed_impact"]
        self.assertEqual(observed["unit"], "trace")
        self.assertEqual((observed["before"]["traces"], observed["before"]["failing_traces"]), (40, 0))
        self.assertEqual((observed["after"]["traces"], observed["after"]["failing_traces"]), (40, 10))
        self.assertEqual(observed["status"], "regression_signal")

    def test_a_workload_mix_shift_with_identical_per_route_rates_is_not_reported_as_a_regression(self):
        # route A never fails, route B fails half the time in BOTH versions; v2 simply receives mostly route B (Simpson's paradox)
        n = 3000
        for version, mix, base_ms in (("v1", (36, 4), 0), ("v2", (4, 36), 100_000)):
            for route, count in zip(("POST /a", "POST /b"), mix):
                for i in range(count):
                    n += 1
                    self.root(n, version=version, route=route, fail=route == "POST /b" and i % 2 == 0, start_ms=base_ms + n * 10)
        observed = self.change()["observed_impact"]
        naive_before = observed["before"]["failing_traces"] / observed["before"]["traces"]
        naive_after = observed["after"]["failing_traces"] / observed["after"]["traces"]
        self.assertGreater(naive_after - naive_before, 0.3, "the unadjusted difference is large")
        self.assertEqual(observed["status"], "no_difference_detected", "adjusting for the route removes it")
        self.assertEqual(observed["strata_compared"], 2)

    def test_non_overlapping_workloads_cannot_be_compared(self):
        for i in range(40):
            self.root(4000 + i, version="v1", route="POST /a", fail=False, start_ms=i * 100)
        for i in range(40):
            self.root(5000 + i, version="v2", route="POST /b", fail=True, start_ms=100_000 + i * 100)
        observed = self.change()["observed_impact"]
        self.assertEqual(observed["status"], "workload_not_comparable")
        self.assertEqual(observed["strata_compared"], 0)

    def test_a_concurrent_change_elsewhere_makes_the_signal_confounded(self):
        for i in range(40):
            self.root(6000 + i, version="v1", route="POST /pay", fail=False, start_ms=i * 100)
        for i in range(40):
            self.root(7000 + i, version="v2", route="POST /pay", fail=i % 2 == 0, start_ms=100_000 + i * 100)
        t = tid(7500)
        self.send(sp(t, sid(750001), "inventory", "reserve", 100_050, 30, version="v9"))  # an unrelated service ships within the hour
        self.send(sp(tid(7501), sid(750101), "inventory", "reserve", 10, 30, version="v8"))
        change = self.change()
        self.assertEqual(change["observed_impact"]["status"], "confounded_by_concurrent_changes")
        self.assertIn("inventory", [c["service"] for c in change["observed_impact"]["concurrent_changes"]])
        self.assertEqual(change["observed_impact"]["causal_status"], "not_established")

    def test_overlapping_versions_are_compared_within_the_overlap_and_labelled_contemporaneous(self):
        for i in range(90):  # a canary: v1 and v2 serve interleaved for the same period
            version = "v2" if i % 2 else "v1"
            self.root(8000 + i, version=version, route="POST /pay", fail=version == "v2" and i % 4 == 1, start_ms=i * 100)
        observed = self.change()["observed_impact"]
        self.assertEqual(observed["design"], "contemporaneous_versions")
        self.assertEqual(observed["status"], "regression_signal")
        self.assertIn("contemporaneous", observed["basis"])

    def test_sequential_before_after_is_labelled_time_confounded_and_no_experiment_is_linked(self):
        for i in range(40):
            self.root(9000 + i, version="v1", route="POST /pay", fail=False, start_ms=i * 100)
        for i in range(40):
            self.root(9500 + i, version="v2", route="POST /pay", fail=i % 2 == 0, start_ms=100_000 + i * 100)
        change = self.change()
        self.assertEqual(change["observed_impact"]["design"], "sequential_before_after")
        self.assertIn("time", change["observed_impact"]["caveat"])
        self.assertEqual(change["experimental_impact"]["status"], "none_linked")
        self.assertIn("predicted_impact", change)
        self.assertNotIn("established_impact", change, "an observational signal is no longer called established")

    def test_few_traces_are_insufficient_evidence(self):
        for i in range(5):
            self.root(9900 + i, version="v1", route="POST /pay", fail=False, start_ms=i * 100)
        for i in range(5):
            self.root(9950 + i, version="v2", route="POST /pay", fail=True, start_ms=100_000 + i * 100)
        self.assertEqual(self.change()["observed_impact"]["status"], "insufficient_evidence")


class PredictedImpactTests(IntelligenceCase):
    def test_callers_and_targeted_regression_cases_are_reported_apart_from_the_observed_signal(self):
        for i in range(40):
            self.checkout(300 + i, gateway_version="v1", start_ms=i * 500)
        for i in range(40):
            failing = i % 2 == 0
            self.checkout(400 + i, gateway_version="v2", store_error="SchemaDrift" if failing else None, store_status=500 if failing else None,
                          message="field renamed" if failing else "", start_ms=100_000 + i * 500)
        self.project()
        change = self.get("/v1/intelligence/changes?service=payments").json()["changes"][0]
        self.assertEqual({c["service"]: c["distance"] for c in change["predicted_impact"]["callers"]}, {"orders": 1, "frontend": 2})
        self.assertIn("not measured", change["predicted_impact"]["basis"])
        self.assertEqual(change["observed_impact"]["status"], "regression_signal")
        cases = change["regression_recommendation"]["cases"]
        self.assertEqual((len(cases), {c["observed_outcome"] for c in cases}), (2, {"failed", "no_error_observed"}))
        self.assertTrue(all(c["replayed"] is False and c["status"] == "recommended" for c in cases))
