"""Differential contract tests for per-span and set-based native persistence."""

import json
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from .helpers import StudioCase, studio_required
from .test_intelligence import sid, sp, tid

if studio_required is not None:
    from agentfabric.studio import telemetry
    from agentfabric.studio.api import create_app
    from fastapi.testclient import TestClient


HEADERS = ("X-AgentFabric-Accepted-Spans", "X-AgentFabric-Duplicate-Spans",
           "X-AgentFabric-Rejected-Spans", "X-AgentFabric-Conflicting-Spans")


@studio_required
class NativeBulkEquivalenceTests(StudioCase):
    def setUp(self):
        super().setUp()
        self.other_workspace, self.other_operator, _ = self.make_workspace("bulk-pair")
        self.base_token = self.post("/v1/connections", {"kind": "python_sdk", "name": "baseline"}).json()["ingest_token"]
        self.bulk_token = self.post("/v1/connections", {"kind": "python_sdk", "name": "bulk"},
                                    key=self.other_operator).json()["ingest_token"]

    def send(self, resources, *, bulk, token=None):
        token = token or (self.bulk_token if bulk else self.base_token)
        with mock.patch.object(telemetry, "is_postgres", return_value=bulk):
            return self.client.post("/v1/otlp/v1/traces", content=json.dumps({"resourceSpans": resources}).encode(),
                                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})

    def pair(self, resources, *, tokens=None):
        baseline = self.send(resources, bulk=False, token=tokens[0] if tokens else None)
        optimized = self.send(resources, bulk=True, token=tokens[1] if tokens else None)
        self.assertEqual((baseline.status_code, optimized.status_code), (200, 200), (baseline.text, optimized.text))
        self.assertEqual([baseline.headers.get(h) for h in HEADERS], [optimized.headers.get(h) for h in HEADERS])
        self.assertEqual(baseline.json(), optimized.json())
        return optimized

    def snapshot(self, trace, *, bulk):
        key = self.other_operator if bulk else self.op_key
        response = self.get(f"/v1/telemetry/traces/{trace}", key=key)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        spans = []
        for row in data["spans"]:
            spans.append({"span_id": row["span_id"], "name": row["name"],
                          "parent_span_id": row["parent_span_id"], "service_name": row["service_name"],
                          "status_code": row["status_code"], "source_connections": len(row["source_connections"]),
                          "source_exports": sorted(s["raw_sha256"] for s in row["source_exports"])})
        verify = self.get(f"/v1/telemetry/traces/{trace}/verify", key=key)
        self.assertEqual(verify.status_code, 200, verify.text)
        return {"watermark": data["watermark"], "span_count": len(spans),
                "integrity_verified": data["integrity_verified"], "spans": spans,
                "verification": {k: verify.json().get(k) for k in ("integrity_verified", "checked_spans")}}

    def compare_trace(self, trace):
        self.assertEqual(self.snapshot(trace, bulk=False), self.snapshot(trace, bulk=True))
        self.assertEqual(self.get(f"/v1/telemetry/traces/{trace}", key=self.viewer_key).status_code, 200)
        self.assertEqual(self.get(f"/v1/telemetry/traces/{trace}", key=self.other_operator).status_code, 200)

    def incident_snapshot(self, *, bulk):
        key = self.other_operator if bulk else self.op_key
        response = self.get("/v1/telemetry/incidents", key=key)
        self.assertEqual(response.status_code, 200, response.text)
        return sorted((x["service_name"], x["span_name"], x["error_type"], x["occurrence_count"])
                      for x in response.json()["incidents"])

    def test_new_duplicate_conflict_split_and_multi_trace_exports_match(self):
        trace = tid(9001)
        fresh = [sp(trace, sid(9100 + i), "frontend" if i == 0 else "payments", "operation", i * 10, 5,
                    parent=sid(9100) if i else "") for i in range(4)]
        self.assertEqual(self.pair(fresh).headers["X-AgentFabric-Accepted-Spans"], "4")
        self.compare_trace(trace)
        self.assertEqual(self.pair(fresh).headers["X-AgentFabric-Duplicate-Spans"], "4")
        other_base = self.post("/v1/connections", {"kind": "python_sdk", "name": "second baseline"}).json()["ingest_token"]
        other_bulk = self.post("/v1/connections", {"kind": "python_sdk", "name": "second bulk"},
                               key=self.other_operator).json()["ingest_token"]
        self.assertEqual(self.pair(fresh, tokens=(other_base, other_bulk)).headers["X-AgentFabric-Duplicate-Spans"], "4")
        self.assertTrue(all(row["source_connections"] == 2 for row in self.snapshot(trace, bulk=True)["spans"]))
        changed = sp(trace, sid(9101), "payments", "changed operation", 10, 5, parent=sid(9100))
        extra = sp(trace, sid(9104), "payments", "new operation", 50, 5, parent=sid(9100))
        response = self.pair([changed, extra])
        self.assertEqual((response.headers["X-AgentFabric-Accepted-Spans"],
                          response.headers["X-AgentFabric-Conflicting-Spans"]), ("1", "1"))
        self.compare_trace(trace)
        self.pair([sp(trace, sid(9105), "worker", "late", 60, 5, parent=sid(9104))])
        self.compare_trace(trace)
        other = tid(9002)
        self.pair([sp(trace, sid(9106), "worker", "extra", 70, 5),
                   sp(other, sid(9200), "worker", "separate trace", 0, 5)])
        self.compare_trace(trace)
        self.compare_trace(other)
        baseline_only = tid(9006)
        self.send([sp(baseline_only, sid(9600), "worker", "private", 0, 5)], bulk=False)
        self.assertEqual(self.get(f"/v1/telemetry/traces/{baseline_only}", key=self.other_operator).status_code, 404)

    def test_incident_heavy_large_batch_matches(self):
        trace = tid(9003)
        resources = [sp(trace, sid(9300 + i), "payments", "charge", i * 10, 5,
                        error="ProviderTimeout", message="provider timed out") for i in range(128)]
        self.assertEqual(self.pair(resources).headers["X-AgentFabric-Accepted-Spans"], "128")
        self.compare_trace(trace)
        self.assertEqual(self.incident_snapshot(bulk=False), self.incident_snapshot(bulk=True))
        self.pair(resources)
        self.assertEqual(self.incident_snapshot(bulk=False), self.incident_snapshot(bulk=True))

    def test_concurrent_exports_match_watermarks_and_provenance(self):
        trace = tid(9004)
        batches = [[sp(trace, sid(9400 + batch * 4 + i), "worker", "concurrent", batch * 100 + i, 5)
                    for i in range(4)] for batch in range(8)]
        for bulk in (False, True):
            with mock.patch.object(telemetry, "is_postgres", return_value=bulk):
                token = self.bulk_token if bulk else self.base_token

                def deliver(resources):
                    return self.client.post("/v1/otlp/v1/traces", content=json.dumps({"resourceSpans": resources}).encode(),
                                            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})

                with ThreadPoolExecutor(max_workers=4) as executor:
                    replies = list(executor.map(deliver, batches))
                self.assertTrue(all(r.status_code == 200 for r in replies), [r.text for r in replies])
                self.assertEqual(sum(int(r.headers["X-AgentFabric-Accepted-Spans"]) for r in replies), 32)
        baseline, optimized = self.snapshot(trace, bulk=False), self.snapshot(trace, bulk=True)
        self.assertEqual(baseline["watermark"], optimized["watermark"])
        self.assertEqual({r["span_id"] for r in baseline["spans"]}, {r["span_id"] for r in optimized["spans"]})
        self.assertTrue(baseline["integrity_verified"] and optimized["integrity_verified"])

    def test_interrupted_bulk_transaction_rolls_back_and_retry_after_restart_succeeds(self):
        trace = tid(9005)
        resources = [sp(trace, sid(9500 + i), "worker", "retry", i * 10, 5) for i in range(4)]
        original = telemetry._bulk_new_trace

        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("injected transaction interruption after writes")

        with mock.patch.object(telemetry, "is_postgres", return_value=True), mock.patch.object(
                telemetry, "_bulk_new_trace", side_effect=interrupt):
            failed = self.client.post("/v1/otlp/v1/traces", content=json.dumps({"resourceSpans": resources}).encode(),
                                      headers={"Authorization": f"Bearer {self.bulk_token}", "Content-Type": "application/json"})
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(self.get(f"/v1/telemetry/traces/{trace}", key=self.other_operator).status_code, 404)
        self.client.close()
        self.client = TestClient(create_app(self.settings), raise_server_exceptions=False)
        self.addCleanup(self.client.close)
        retry = self.send(resources, bulk=True)
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.headers["X-AgentFabric-Accepted-Spans"], "4")
        snap = self.snapshot(trace, bulk=True)
        self.assertEqual((snap["span_count"], snap["watermark"], snap["integrity_verified"]), (4, 4, True))
