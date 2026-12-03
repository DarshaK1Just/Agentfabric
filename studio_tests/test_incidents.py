"""Incidents: grouping, classification, causal timelines, honest hypotheses, harness safety."""

import json
import os
import time
import unittest

from .helpers import StudioCase

NOW = "2026-12-01T10:00:00.000Z"


class IncidentCase(StudioCase):
    def setUp(self):
        super().setUp()
        self.token = self.post("/v1/connections", {"kind": "python_sdk", "name": "sdk"}).json()["ingest_token"]
        self._n = 0

    def failed_run(self, execution, error_type, message, *, tool="issue_refund", agent="support-bot", args=None, result=None,
                   revision="v1", call_result=None):
        """Ingest a complete failed execution the way the SDK reports it."""
        def ev(kind, payload, n):
            return {"execution_id": execution, "event_id": f"{execution}:{n}", "kind": kind, "occurred_at": f"2026-12-01T10:00:0{n}.000Z",
                    "agent": agent, "revision": revision, "payload": payload}
        events = [ev("execution_started", {}, 1)]
        n = 2
        if call_result is not None:
            events += [ev("tool_call", {"tool": "lookup_order", "args": args or {}}, n),
                       ev("tool_result", {"tool": "lookup_order", "result": call_result}, n + 1)]
            n += 2
        events += [ev("tool_call", {"tool": tool, "args": args or {}}, n), ev("error", {"type": error_type, "message": message}, n + 1),
                   ev("execution_finished", {"status": "failed"}, n + 2)]
        r = self.post("/v1/ingest/events", {"events": events}, key=self.token)
        self.assertEqual(r.status_code, 200, r.text)

    def incidents(self, **query):
        qs = "&".join(f"{k}={v}" for k, v in query.items())
        return self.get(f"/v1/incidents?{qs}").json()["items"]


class GroupingAndClassificationTests(IncidentCase):
    def test_equivalent_failures_group_under_one_fingerprint_and_different_ones_do_not(self):
        self.failed_run("e1", "LookupError", "order A-102 not found", tool="lookup_order")
        self.failed_run("e2", "LookupError", "order B-77 not found", tool="lookup_order")
        self.failed_run("e3", "LookupError", "order 9f8e7d6c5b4a not found", tool="lookup_order")
        self.failed_run("e4", "LookupError", "customer record is missing", tool="lookup_order")
        items = self.incidents()
        self.assertEqual(sorted(i["occurrence_count"] for i in items), [1, 3])
        big = next(i for i in items if i["occurrence_count"] == 3)
        self.assertEqual((big["classification"], big["tool"], big["agent"]), ("data", "lookup_order", "support-bot"))
        self.assertTrue(big["first_seen"] <= big["last_seen"])
        # idempotent: listing again changes nothing
        self.assertEqual(sorted(i["occurrence_count"] for i in self.incidents()), [1, 3])

    def test_classification_severity_rules_and_search(self):
        cases = [("PermissionError", "403 forbidden for scope refunds:write", "issue_refund", "authorization", "Critical"),
                 ("TimeoutError", "upstream timed out after 30s", "issue_refund", "infrastructure", "High"),
                 ("ValueError", "context length exceeded for model", "summarize", "model", "Medium"),
                 ("KeyError", "validation failed: schema mismatch", "lookup_order", "data", "Medium"),
                 ("RuntimeError", "cannot refund an order that is still processing", "issue_refund", "tool", "High")]
        for index, (etype, message, tool, *_rest) in enumerate(cases):
            self.failed_run(f"c{index}", etype, message, tool=tool)
        found = {i["error_type"]: i for i in self.incidents()}
        for etype, _m, _t, label, severity in cases:
            self.assertEqual((found[etype]["classification"], found[etype]["severity"]), (label, severity), etype)
        self.assertEqual(len(self.incidents(classification="authorization")), 1)
        self.assertEqual(len(self.incidents(q="summarize")), 1)
        detail = self.get(f"/v1/incidents/{found['RuntimeError']['id']}").json()
        self.assertTrue(detail["classification_basis"]["heuristic"])  # labelled as a heuristic, not a diagnosis

    def test_workspaces_are_isolated_and_only_operators_can_edit(self):
        self.failed_run("iso", "RuntimeError", "boom", tool="t")
        incident = self.incidents()[0]
        _, other_key, _ = self.make_workspace("other")
        self.assertEqual(self.get("/v1/incidents", key=other_key).json()["items"], [])
        self.assertEqual(self.get(f"/v1/incidents/{incident['id']}", key=other_key).status_code, 404)
        patch = lambda key, body: self.client.patch(f"/v1/incidents/{incident['id']}", json=body,
                                                    headers={"Authorization": f"Bearer {key}"})
        self.assertEqual(patch(self.viewer_key, {"status": "resolved"}).status_code, 403)
        self.assertEqual(patch(other_key, {"status": "resolved"}).status_code, 404)
        self.assertEqual(patch(self.op_key, {}).status_code, 422)

    def test_status_owner_severity_are_kept_and_audited_and_a_recurrence_reopens_a_resolved_incident(self):
        self.failed_run("r1", "RuntimeError", "refund declined for order A-1", tool="issue_refund")
        incident = self.incidents()[0]
        r = self.client.patch(f"/v1/incidents/{incident['id']}", headers={"Authorization": f"Bearer {self.op_key}"},
                              json={"status": "resolved", "owner": "payments-team", "severity": "Medium"})
        self.assertEqual((r.json()["status"], r.json()["owner"], r.json()["severity"]), ("resolved", "payments-team", "Medium"))
        self.failed_run("r2", "RuntimeError", "refund declined for order A-2", tool="issue_refund")  # it happened again
        again = self.incidents()[0]
        self.assertEqual((again["status"], again["occurrence_count"]), ("open", 2))  # a regression, not a new problem
        self.assertEqual((again["owner"], again["severity"]), ("payments-team", "Medium"))  # human decisions survive
        actions = [a["action"] for a in self.get("/v1/audit").json()["items"]]
        self.assertIn("incident.update", actions)


class DetailHonestyTests(IncidentCase):
    def test_observed_facts_and_hypotheses_are_separate_and_nothing_is_called_confirmed(self):
        # a success first, so "other executions succeeded" is a real observed fact
        self.post("/v1/ingest/events", {"events": [
            {"execution_id": "ok1", "event_id": "ok1:1", "kind": "execution_started", "occurred_at": NOW, "agent": "support-bot", "payload": {}},
            {"execution_id": "ok1", "event_id": "ok1:2", "kind": "tool_call", "occurred_at": NOW, "agent": "support-bot",
             "payload": {"tool": "issue_refund"}},
            {"execution_id": "ok1", "event_id": "ok1:3", "kind": "execution_finished", "occurred_at": NOW, "agent": "support-bot",
             "payload": {"status": "succeeded"}}]}, key=self.token)
        self.failed_run("h1", "TimeoutError", "upstream timed out", tool="issue_refund")
        detail = self.get(f"/v1/incidents/{self.incidents()[0]['id']}").json()
        kinds = {h["id"]: h["kind"] for h in detail["hypotheses"]}
        self.assertEqual(kinds["obs-origin"], "observed")
        self.assertEqual(kinds["obs-other-successes"], "observed")
        self.assertEqual(kinds["hyp-infrastructure"], "hypothesis")
        for h in detail["hypotheses"]:
            if h["kind"] == "hypothesis":
                self.assertEqual((h["status"], h["confidence"]), ("unconfirmed", "low"))
        self.assertNotIn("confirmed", json.dumps(detail["hypotheses"]).replace("unconfirmed", ""))

    def test_expected_outcome_is_unknown_not_invented_and_capabilities_are_distinguished(self):
        self.failed_run("x1", "RuntimeError", "boom", tool="t")
        detail = self.get(f"/v1/incidents/{self.incidents()[0]['id']}").json()
        eva = detail["expected_vs_actual"]
        self.assertIsNone(eva["expected"])
        self.assertTrue(eva["missing_prerequisites"])
        self.assertEqual(eva["actual"]["error_type"], "RuntimeError")
        caps = detail["capabilities"]
        self.assertEqual(caps["observation"]["state"], "available")
        self.assertEqual(caps["replay"]["state"], "available")
        self.assertEqual(caps["governance"]["state"], "unavailable")  # observed agents are not mediated
        self.assertEqual(caps["reproduction"]["state"], "missing_prerequisites")
        joined = " ".join(caps["reproduction"]["missing"])
        for prerequisite in ("Recorded tool responses", "registered reproduction harness", "Isolated runner"):
            self.assertIn(prerequisite, joined)

    def test_causal_timeline_marks_the_span_ancestry_of_an_otlp_failure(self):
        trace, root, child, sibling = "a" * 32, "1" * 16, "2" * 16, "3" * 16
        ns = lambda ms: str(int(time.time() * 1e9) + ms * 1_000_000)

        def span(span_id, parent, name, start, end, code=1, attrs=(), events=()):
            return {"traceId": trace, "spanId": span_id, "parentSpanId": parent, "name": name, "startTimeUnixNano": ns(start),
                    "endTimeUnixNano": ns(end), "status": {"code": code}, "attributes": list(attrs), "events": list(events)}
        doc = {"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "otel-bot"}}]},
                                  "scopeSpans": [{"spans": [
                                      span(sibling, root, "execute_tool lookup", 1, 2, attrs=[{"key": "gen_ai.tool.name", "value": {"stringValue": "lookup"}}]),
                                      span(child, root, "execute_tool issue_refund", 3, 4, code=2,
                                           attrs=[{"key": "gen_ai.tool.name", "value": {"stringValue": "issue_refund"}}],
                                           events=[{"name": "exception", "timeUnixNano": ns(4), "attributes": [
                                               {"key": "exception.type", "value": {"stringValue": "RuntimeError"}},
                                               {"key": "exception.message", "value": {"stringValue": "refund declined"}}]}]),
                                      span(root, "", "agent.run", 0, 6, code=2)]}]}]}
        r = self.client.post("/v1/otlp/legacy/v1/traces", content=json.dumps(doc).encode(),
                             headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 200)
        incident = next(i for i in self.incidents() if i["agent"] == "otel-bot")
        self.assertEqual(incident["tool"], "issue_refund")
        timeline = self.get(f"/v1/incidents/{incident['id']}").json()["timeline"]
        roles = {(t["title"], t["kind"]): t["role"] for t in timeline}
        failure = [t for t in timeline if t["role"] == "failure"]
        self.assertEqual(len(failure), 1)
        self.assertTrue(failure[0]["title"].startswith("Error: RuntimeError"))
        self.assertTrue(any(t["role"] == "cause_path" and "issue_refund" in t["title"] for t in timeline))
        self.assertTrue(any(t["role"] == "context" and "lookup" in t["title"] for t in timeline))  # a sibling is context, not cause
        self.assertTrue(all(t["role"] in ("context", "cause_path", "failure", "after") for t in timeline))


class HarnessSafetyTests(IncidentCase):
    def test_harness_code_is_parsed_never_executed_by_the_api(self):
        marker = os.path.join(str(self.data_dir), "PWNED")
        evil = f"import os\nos.system('touch {marker}')\nopen({marker!r}, 'w').write('x')\n\ndef run(ctx):\n    return 1\n"
        r = self.post("/v1/harnesses", {"name": "evil", "code": evil})
        self.assertEqual(r.status_code, 201)  # stored for the isolated runner...
        self.assertFalse(os.path.exists(marker))  # ...but the API never ran it
        self.assertFalse(any(p == "PWNED" for p in os.listdir(self.data_dir)))

    def test_invalid_oversized_and_wrongly_shaped_harnesses_are_rejected(self):
        for code, expect in (("def run(:", "invalid_code"), ("x = 1", "invalid_harness"), ("def run():\n    return 1", "invalid_harness"),
                             ("def run(ctx):\n    return 1\n" + "#" * 70000, None), ("def run(ctx):\n\x00", "invalid_code")):
            r = self.post("/v1/harnesses", {"name": "bad", "code": code})
            self.assertIn(r.status_code, (422,), code[:20])
            if expect:
                self.assertEqual(r.json()["error"]["code"], expect)
        self.assertEqual(self.post("/v1/harnesses", {"name": "../etc", "code": "def run(ctx):\n    return 1"}).status_code, 422)

    def test_harnesses_are_versioned_digest_bound_and_idempotent(self):
        a = self.post("/v1/harnesses", {"name": "refund", "code": "def run(ctx):\n    return 1\n"})
        same = self.post("/v1/harnesses", {"name": "refund", "code": "def run(ctx):\n    return 1\n"})
        b = self.post("/v1/harnesses", {"name": "refund", "code": "def run(ctx):\n    return 2\n"})
        self.assertEqual((a.status_code, same.status_code, b.status_code), (201, 200, 201))
        self.assertEqual(same.json()["id"], a.json()["id"])  # identical code is one immutable artifact
        self.assertEqual((a.json()["version"], b.json()["version"]), (1, 2))
        self.assertNotEqual(a.json()["code_digest"], b.json()["code_digest"])
        self.assertEqual(self.get(f"/v1/harnesses/{a.json()['id']}").json()["code"], "def run(ctx):\n    return 1\n")
        self.assertEqual(self.client.put(f"/v1/harnesses/{a.json()['id']}", json={"code": "x"},
                                         headers={"Authorization": f"Bearer {self.op_key}"}).status_code, 405)  # no edit endpoint
        _, other_key, _ = self.make_workspace("other")
        self.assertEqual(self.get(f"/v1/harnesses/{a.json()['id']}", key=other_key).status_code, 404)

    def test_reproduction_is_refused_with_the_exact_missing_prerequisite_when_the_runner_is_disabled(self):
        self.failed_run("rp", "RuntimeError", "cannot refund an order that is still processing", tool="issue_refund",
                        args={"order_id": "A-102"}, call_result={"order_id": "A-102", "status": "processing"})
        incident = self.incidents()[0]
        harness = self.post("/v1/harnesses", {"name": "h", "code": "def run(ctx):\n    return 1"}).json()
        no_harness = self.post(f"/v1/incidents/{incident['id']}/repro-cases", {"name": "case"}).json()
        self.assertEqual(sorted(no_harness["missing_prerequisites"]), ["harness", "isolated_runner"])
        self.assertEqual(no_harness["tool_responses"], 2)  # the lookup result and the recorded error
        self.assertEqual(self.post(f"/v1/repro-cases/{no_harness['id']}/runs").json()["error"]["code"], "harness_required")
        case = self.post(f"/v1/incidents/{incident['id']}/repro-cases", {"name": "case2", "harness_id": harness["id"]}).json()
        self.assertEqual(case["missing_prerequisites"], ["isolated_runner"])
        refused = self.post(f"/v1/repro-cases/{case['id']}/runs")
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (409, "runner_unavailable"))
        self.assertIn("disabled", refused.json()["error"]["message"])
        self.assertEqual(self.get("/v1/jobs").json()["items"], [])  # nothing was queued, nothing can run


class FixtureVersioningTests(IncidentCase):
    def setUp(self):
        super().setUp()
        self.failed_run("fv", "RuntimeError", "cannot refund an order that is still processing", tool="issue_refund",
                        args={"order_id": "A-102"}, call_result={"order_id": "A-102", "status": "processing", "amount": 7300})
        self.incident = self.incidents()[0]
        harness = self.post("/v1/harnesses", {"name": "h", "code": "def run(ctx):\n    return 1"}).json()
        self.v1 = self.post(f"/v1/incidents/{self.incident['id']}/repro-cases", {"name": "case", "harness_id": harness["id"]}).json()

    def edited(self, **overrides):
        body = {"tool_responses": [{"tool": "lookup_order", "args": {"order_id": "A-102"},
                                    "result": {"status": "shipped", "amount": 7300}}], **overrides}
        return self.post(f"/v1/repro-cases/{self.v1['id']}/versions", body)

    def test_editing_creates_a_new_immutable_version_and_leaves_the_old_one_untouched(self):
        r = self.edited(note="what if the order had shipped?")
        self.assertEqual(r.status_code, 201, r.text)
        v2 = r.json()
        self.assertEqual((v2["version"], v2["parent_case_id"], v2["note"]), (2, self.v1["id"], "what if the order had shipped?"))
        self.assertNotEqual(v2["fixtures_digest"], self.v1["fixtures_digest"])
        old = self.get(f"/v1/repro-cases/{self.v1['id']}").json()
        self.assertEqual(old["fixtures_digest"], self.v1["fixtures_digest"])  # the original is exactly as recorded
        self.assertEqual(old["superseded_by"], v2["id"])
        self.assertEqual(self.edited().status_code, 409)  # only the latest version can be edited
        self.assertEqual(self.edited().json()["error"]["code"], "not_latest_version")
        self.assertIn("repro_case.new_version", [a["action"] for a in self.get("/v1/audit").json()["items"]])

    def test_the_expected_failure_condition_is_editable_and_normalized(self):
        v2 = self.edited(expected={"error_type": "RuntimeError", "pattern": "Order A-77 cannot be refunded"}).json()
        self.assertEqual(v2["expected"]["pattern"], "order <v> cannot be refunded")  # variable parts collapse, like fingerprints
        self.assertEqual(v2["expected"]["error_type"], "RuntimeError")

    def test_invalid_fixtures_are_rejected(self):
        bad = [[{"tool": "../x", "result": 1}], [{"tool": "t"}], [{"tool": "t", "result": 1, "extra": 1}],
               [{"tool": "t", "args": [], "result": 1}], [{"tool": "t", "error": {"message": "no type"}}],
               [{"tool": "t", "result": "x" * 70000}], [{"tool": "t", "result": 1}] * 51]
        for responses in bad:
            r = self.post(f"/v1/repro-cases/{self.v1['id']}/versions", {"tool_responses": responses})
            self.assertEqual(r.status_code, 422, str(responses)[:60])
        self.assertEqual(self.post(f"/v1/repro-cases/{self.v1['id']}/versions", {"tool_responses": []}).status_code, 422)
        self.assertEqual(self.post(f"/v1/repro-cases/{self.v1['id']}/versions", {"tool_responses": [{"tool": "t", "result": 1}],
                                                                                  "expected": {"error_type": ""}}).status_code, 422)
        self.assertIsNone(self.get(f"/v1/repro-cases/{self.v1['id']}").json()["superseded_by"])  # nothing was created

    def test_versions_are_workspace_scoped_and_operator_only(self):
        _, other_key, _ = self.make_workspace("other")
        body = {"tool_responses": [{"tool": "t", "result": 1}]}
        self.assertEqual(self.post(f"/v1/repro-cases/{self.v1['id']}/versions", body, key=other_key).status_code, 404)
        self.assertEqual(self.post(f"/v1/repro-cases/{self.v1['id']}/versions", body, key=self.viewer_key).status_code, 403)

    def test_incident_search_covers_error_type_pattern_classification_and_owner(self):
        self.failed_run("fv2", "TimeoutError", "upstream timed out after 30s", tool="charge_card")
        target = next(i for i in self.incidents() if i["error_type"] == "TimeoutError")
        self.client.patch(f"/v1/incidents/{target['id']}", headers={"Authorization": f"Bearer {self.op_key}"}, json={"owner": "billing-oncall"})
        for query, expected in (("timeouterror", 1), ("timed out", 1), ("infrastructure", 1), ("billing-oncall", 1), ("charge_card", 1),
                                ("nothing-matches-this", 0)):
            self.assertEqual(len(self.incidents(q=query.replace(" ", "%20"))), expected, query)


if __name__ == "__main__":
    unittest.main()
