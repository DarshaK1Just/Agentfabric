"""Native OTLP observation contract, separate from authoritative external executions."""

import gzip
import json
import time

from .helpers import StudioCase, studio_required, otel_required


def envelope(trace="a" * 32, parent="", service="frontend", version="v1", span="b" * 16, links=()):
    now = time.time_ns()
    raw = {"traceId": trace, "spanId": span, "name": service + ".work", "startTimeUnixNano": str(now),
           "endTimeUnixNano": str(now + 1234567), "status": {"code": 1},
           "links": [{"traceId": t, "spanId": s} for t, s in links]}
    if parent:
        raw["parentSpanId"] = parent
    return {"resourceSpans": [{"resource": {"attributes": [
        {"key": "service.name", "value": {"stringValue": service}},
        {"key": "service.version", "value": {"stringValue": version}}]},
        "scopeSpans": [{"scope": {"name": "native-test", "version": "1.2"}, "spans": [raw]}]}]}


@studio_required
class NativeTelemetryTests(StudioCase):
    def setUp(self):
        super().setUp()
        self.token = self.post("/v1/connections", {"kind": "python_sdk", "name": "native"}).json()["ingest_token"]

    def send(self, doc, token=None, compressed=False):
        body = json.dumps(doc).encode()
        headers = {"Authorization": f"Bearer {token or self.token}", "Content-Type": "application/json"}
        if compressed:
            body = gzip.compress(body)
            headers["Content-Encoding"] = "gzip"
        return self.client.post("/v1/otlp/v1/traces", content=body, headers=headers)

    def read(self, trace="a" * 32, key=None):
        return self.get(f"/v1/telemetry/traces/{trace}", key=key)

    def test_native_connection_activity_is_durable_and_immediately_visible_without_a_hot_row(self):
        document = envelope()
        first = self.send(document)
        self.assertEqual(first.status_code, 200, first.text)
        row = self.conn.execute("SELECT id,status,last_event_at FROM connections WHERE name='native'").fetchone()
        self.assertEqual(row["status"], "receiving")
        self.assertIsNone(row["last_event_at"], "high-volume native exports must not rewrite the connection row")
        view = next(item for item in self.get("/v1/connections").json()["items"] if item["id"] == row["id"])
        self.assertEqual(view["status"], "receiving")
        self.assertIsNotNone(view["last_event_at"])
        second = self.send(document)  # duplicate delivery still counts as connection activity
        self.assertEqual(second.headers["X-AgentFabric-Duplicate-Spans"], "1")
        receipts = self.conn.execute("SELECT COUNT(*) FROM telemetry_connection_activity WHERE connection_id=?",
                                     (row["id"],)).fetchone()[0]
        self.assertEqual(receipts, 2)
        updated = next(item for item in self.get("/v1/connections").json()["items"] if item["id"] == row["id"])
        self.assertGreaterEqual(updated["last_event_at"], view["last_event_at"])
        checked = self.post(f"/v1/connections/{row['id']}/verify")
        self.assertEqual(checked.status_code, 200, checked.text)
        self.assertEqual(checked.json()["status"], "awaiting_events")
        again = self.send(document)
        self.assertEqual(again.status_code, 200, again.text)
        resumed = next(item for item in self.get("/v1/connections").json()["items"] if item["id"] == row["id"])
        self.assertEqual(resumed["status"], "receiving")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM telemetry_connection_activity WHERE connection_id=?",
                                           (row["id"],)).fetchone()[0], 3)

    def test_native_multi_service_provenance_and_no_business_completion(self):
        root = envelope()
        child = envelope(parent="b" * 16, service="worker", version="v2", span="c" * 16,
                         links=[("d" * 32, "e" * 16)])
        root["resourceSpans"].extend(child["resourceSpans"])
        response = self.send(root)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["X-AgentFabric-Accepted-Spans"], "2")
        self.assertEqual(self.get("/v1/external-executions").json()["items"], [])
        detail = self.read().json()
        self.assertEqual(detail["trust_class"], "telemetry_observation")
        self.assertTrue(detail["integrity_verified"])
        self.assertEqual(detail["structure"], "connected")
        self.assertEqual(detail["business_outcome"], "unverified")
        spans = {s["span_id"]: s for s in detail["spans"]}
        self.assertEqual({s["service_name"] for s in spans.values()}, {"frontend", "worker"})
        self.assertEqual(spans["c" * 16]["service_version"], "v2")
        self.assertEqual(spans["c" * 16]["parent_span_id"], "b" * 16)
        self.assertEqual(spans["c" * 16]["scope"]["version"], "1.2")
        self.assertEqual(len(spans["c" * 16]["source_exports"][0]["raw_sha256"]), 64)
        self.assertEqual(spans["c" * 16]["links"], [{"trace_id": "d" * 32, "span_id": "e" * 16, "attributes": {}}])
        self.assertEqual(int(spans["b" * 16]["end_ns"]) - int(spans["b" * 16]["start_ns"]), 1234567)

    def test_split_child_first_duplicates_conflict_and_source_attribution(self):
        child = envelope(parent="b" * 16, service="worker", span="c" * 16)
        first = self.send(child)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.read().json()["structure"], "partial")
        second = self.send(envelope())
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(self.read().json()["structure"], "connected")
        self.assertEqual(self.send(child).headers["X-AgentFabric-Duplicate-Spans"], "1")
        other = self.post("/v1/connections", {"kind": "python_sdk", "name": "other"}).json()["ingest_token"]
        self.assertEqual(self.send(child, token=other).status_code, 200)
        self.assertEqual(len(next(s for s in self.read().json()["spans"] if s["span_id"] == "c" * 16)["source_connections"]), 2)
        changed = json.loads(json.dumps(child))
        changed["resourceSpans"][0]["resource"]["attributes"][0]["value"]["stringValue"] = "forged"
        conflict = self.send(changed)
        self.assertEqual(conflict.status_code, 200)
        self.assertEqual(conflict.headers["X-AgentFabric-Conflicting-Spans"], "1")
        self.assertEqual(conflict.headers["X-AgentFabric-Rejected-Spans"], "1")
        self.assertEqual(conflict.json()["partialSuccess"]["rejectedSpans"], "1")
        view = self.read().json()
        self.assertEqual(len(view["spans"]), 2)
        self.assertEqual(view["conflicting_offers"], 1)
        stored = next(s for s in view["spans"] if s["span_id"] == "c" * 16)
        self.assertNotEqual(stored["resource"].get("service.name"), "forged")

    def test_tenant_scope_and_compression(self):
        self.assertEqual(self.send(envelope(), compressed=True).status_code, 200)
        other_ws, other_key, _ = self.make_workspace("foreign")
        self.assertEqual(self.read(key=other_key).status_code, 404)
        self.assertEqual(self.send(envelope(trace="f" * 32), token=other_key).status_code, 403)

    def test_partial_success_counts_invalid_span_and_preserves_valid_one(self):
        valid = envelope(trace="f" * 32)
        invalid = envelope(trace="f" * 32, span="0" * 16, service="bad")
        valid["resourceSpans"].extend(invalid["resourceSpans"])
        response = self.send(valid)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["X-AgentFabric-Accepted-Spans"], "1")
        self.assertEqual(response.headers["X-AgentFabric-Rejected-Spans"], "1")
        self.assertEqual(response.json()["partialSuccess"]["rejectedSpans"], "1")
        self.assertEqual(len(self.read("f" * 32).json()["spans"]), 1)

    def test_conflict_rejects_only_the_conflicting_span_and_commits_the_rest(self):
        first = envelope(trace="1" * 32)
        second = envelope(trace="2" * 32, span="c" * 16)
        first["resourceSpans"].extend(second["resourceSpans"])
        response = self.send(first)
        self.assertEqual(response.headers["X-AgentFabric-Accepted-Spans"], "2")
        self.assertEqual(len(self.read("1" * 32).json()["spans"]), 1)
        self.assertEqual(len(self.read("2" * 32).json()["spans"]), 1)
        third = envelope(trace="3" * 32, span="d" * 16)
        changed = envelope(trace="1" * 32, service="different")
        third["resourceSpans"].extend(changed["resourceSpans"])
        mixed = self.send(third)
        self.assertEqual(mixed.status_code, 200, mixed.text)
        self.assertEqual(mixed.headers["X-AgentFabric-Accepted-Spans"], "1")
        self.assertEqual(mixed.headers["X-AgentFabric-Conflicting-Spans"], "1")
        self.assertEqual(len(self.read("3" * 32).json()["spans"]), 1)
        self.assertEqual(self.read("1" * 32).json()["conflicting_offers"], 1)

    def walk(self, trace, limit=2, between=None):
        """Snapshot walk: pin the watermark on page one, then follow next_after with the same watermark."""
        seen, page = [], self.get(f"/v1/telemetry/traces/{trace}?limit={limit}").json()
        watermark = page["watermark"]
        while True:
            seen += [s["span_id"] for s in page["spans"]]
            if between:
                between()
                between = None
            if page["next_after"] is None:
                return seen, watermark
            page = self.get(f"/v1/telemetry/traces/{trace}?limit={limit}&after={page['next_after']}&watermark={watermark}").json()

    def test_snapshot_walk_is_exact_while_spans_arrive_and_continuation_finds_the_rest(self):
        doc = envelope(trace="7" * 32)
        raw = doc["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        doc["resourceSpans"][0]["scopeSpans"][0]["spans"] = [dict(raw, spanId=f"{i * 2 + 2:016x}") for i in range(5)]
        self.assertEqual(self.send(doc).status_code, 200)
        initial = {f"{i * 2 + 2:016x}" for i in range(5)}
        late_ids = [f"{1:016x}", f"{99:016x}"]  # one sorts before every id, one after: neither may disturb the walk
        seen, watermark = self.walk("7" * 32, between=lambda: [self.send(envelope(trace="7" * 32, span=s)) for s in late_ids])
        self.assertEqual(len(seen), len(set(seen)), "no duplicates")
        self.assertEqual(set(seen), initial, "exactly the spans that existed at the watermark")
        head = self.get(f"/v1/telemetry/traces/{'7' * 32}?limit=2&watermark={watermark}").json()
        self.assertTrue(head["newer_available"])
        self.assertEqual(head["total_span_count"], 5)
        rest = self.get(f"/v1/telemetry/traces/{'7' * 32}?after={head['continue_from']}").json()
        self.assertEqual({s["span_id"] for s in rest["spans"]}, set(late_ids), "continuation omits nothing")
        for bad in ("after=-1", "watermark=999", "after=3&watermark=2"):
            self.assertIn(self.get(f"/v1/telemetry/traces/{'7' * 32}?{bad}").status_code, (422,))

    def test_concurrent_ingestion_cannot_omit_or_duplicate_evidence(self):
        import threading
        trace = "8" * 32
        self.assertEqual(self.send(envelope(trace=trace, span=f"{1:016x}")).status_code, 200)
        stop, sent, errors = threading.Event(), [f"{1:016x}"], []

        def writer(base):
            n = 0
            while not stop.is_set() and n < 40:
                span = f"{base + n:016x}"
                response = self.send(envelope(trace=trace, span=span))
                (sent if response.status_code == 200 else errors).append(span if response.status_code == 200 else response.status_code)
                n += 1

        threads = [threading.Thread(target=writer, args=(1000 * (i + 1),)) for i in range(3)]
        for thread in threads:
            thread.start()
        collected, after = [], 0
        for _ in range(6):  # repeated snapshot walks chained with continue_from
            page = self.get(f"/v1/telemetry/traces/{trace}?limit=7&after={after}").json()
            watermark = page["watermark"]
            while True:
                collected += [s["ingest_seq"] for s in page["spans"]]
                if page["next_after"] is None:
                    break
                page = self.get(f"/v1/telemetry/traces/{trace}?limit=7&after={page['next_after']}&watermark={watermark}").json()
            after = watermark
        for thread in threads:
            thread.join()
        stop.set()
        page = self.get(f"/v1/telemetry/traces/{trace}?limit=1000&after={after}").json()
        collected += [s["ingest_seq"] for s in page["spans"]]
        self.assertEqual(errors, [])
        self.assertEqual(sorted(collected), list(range(1, len(sent) + 1)), "every committed span exactly once, no gaps")
        self.assertEqual(len(sent), len(set(sent)))

    def test_repeated_and_distinct_conflicts_use_bounded_storage(self):
        self.assertEqual(self.send(envelope(trace="5" * 32)).status_code, 200)
        forged = envelope(trace="5" * 32, service="forged")
        for _ in range(30):
            self.assertEqual(self.send(forged).headers["X-AgentFabric-Conflicting-Spans"], "1")
        rows = self.conn.execute("SELECT delivery_count FROM telemetry_span_conflicts").fetchall()
        self.assertEqual([r[0] for r in rows], [30], "identical redelivery is one row with a count")
        for i in range(40):
            self.send(envelope(trace="5" * 32, service=f"variant-{i}"))
        count = self.conn.execute("SELECT COUNT(*) FROM telemetry_span_conflicts").fetchone()[0]
        self.assertEqual(count, 16)
        overflow = self.conn.execute("SELECT conflict_overflow FROM telemetry_spans").fetchone()[0]
        self.assertEqual(overflow, 40 - 15)
        self.assertEqual(self.read("5" * 32).json()["conflicting_offers"], 30 + 40)

    def test_missing_source_provenance_fails_readback_integrity(self):
        self.assertEqual(self.send(envelope()).status_code, 200)
        self.conn.execute("DELETE FROM telemetry_span_sources WHERE workspace_id=? AND trace_id=?",
                          (self.workspace, "a" * 32))
        self.assertFalse(self.read().json()["integrity_verified"])

    def test_oversized_resource_keeps_service_identity_and_long_name_is_rejected(self):
        doc = envelope(trace="9" * 32)
        doc["resourceSpans"][0]["resource"]["attributes"].extend(
            {"key": f"extra.{i}", "value": {"stringValue": "x" * 1800}} for i in range(10))
        self.assertEqual(self.send(doc).status_code, 200)
        span = self.read("9" * 32).json()["spans"][0]
        self.assertEqual((span["service_name"], span["service_version"]), ("frontend", "v1"))
        long_name = envelope(trace="8" * 32)
        long_name["resourceSpans"][0]["resource"]["attributes"][0]["value"]["stringValue"] = "s" * 129
        rejected = self.send(long_name)
        self.assertEqual(rejected.status_code, 200)
        self.assertEqual(rejected.headers["X-AgentFabric-Rejected-Spans"], "1")

    def test_malformed_nested_json_returns_client_error(self):
        for mutate in (
            lambda d: d["resourceSpans"][0].update(resource="bad"),
            lambda d: d["resourceSpans"][0]["scopeSpans"][0].update(scope="bad"),
            lambda d: d["resourceSpans"][0]["scopeSpans"][0]["spans"][0].update(status="bad"),
            lambda d: d["resourceSpans"][0]["scopeSpans"][0]["spans"][0].update(links=["bad"]),
        ):
            doc = envelope(trace="7" * 32)
            mutate(doc)
            response = self.send(doc)
            self.assertEqual(response.status_code, 400, response.text)

    def test_long_trace_pages_and_full_integrity_verification(self):
        doc = envelope(trace="6" * 32)
        raw = doc["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        doc["resourceSpans"][0]["scopeSpans"][0]["spans"] = []
        for i in range(1000):
            span = dict(raw, spanId=f"{i + 1:016x}")
            doc["resourceSpans"][0]["scopeSpans"][0]["spans"].append(span)
        first = self.send(doc)
        self.assertEqual(first.status_code, 200, first.text)
        last = envelope(trace="6" * 32, span=f"{1001:016x}")
        self.assertEqual(self.send(last).status_code, 200)
        page1 = self.read("6" * 32).json()
        page2 = self.get(f"/v1/telemetry/traces/{'6' * 32}?after={page1['next_after']}&watermark={page1['watermark']}").json()
        self.assertEqual((page1["span_count_returned"], page2["span_count_returned"]), (1000, 1))
        self.assertEqual(page1["total_span_count"], 1001)
        self.assertTrue(self.get(f"/v1/telemetry/traces/{'6' * 32}/verify").json()["integrity_verified"])


@otel_required
class NativeProtobufTests(StudioCase):
    def setUp(self):
        super().setUp()
        self.token = self.post("/v1/connections", {"kind": "python_sdk", "name": "native"}).json()["ingest_token"]

    def read(self, trace_id):
        return self.get(f"/v1/telemetry/traces/{trace_id}")

    def test_real_exporter_multi_resource_and_link(self):
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans

        outputs = []
        for service in ("frontend", "worker"):
            memory = InMemorySpanExporter()
            provider = TracerProvider(resource=Resource.create({"service.name": service, "service.version": service + "-1"}))
            provider.add_span_processor(SimpleSpanProcessor(memory))
            outputs.append((provider, memory))
        front, worker = outputs[0][0].get_tracer("front"), outputs[1][0].get_tracer("worker")
        with front.start_as_current_span("root") as root:
            parent = trace.set_span_in_context(root)
            with worker.start_as_current_span("child", context=parent, links=[trace.Link(root.get_span_context())]):
                pass
        payload = encode_spans([s for _, memory in outputs for s in memory.get_finished_spans()]).SerializeToString()
        response = self.client.post("/v1/otlp/v1/traces", content=payload,
                                    headers={"Authorization": f"Bearer {self.token}",
                                             "Content-Type": "application/x-protobuf"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["X-AgentFabric-Accepted-Spans"], "2")
        from agentfabric.studio.otlp import decode
        decoded = decode(payload, "application/x-protobuf")
        trace_id = decoded[0]["trace_id"]
        view = self.read(trace_id).json()
        self.assertTrue(view["integrity_verified"])
        self.assertEqual({s["service_name"] for s in view["spans"]}, {"frontend", "worker"})
        child = next(s for s in view["spans"] if s["name"] == "child")
        self.assertEqual(child["links"][0]["trace_id"], trace_id)

    def test_protobuf_failure_uses_otlp_status_encoding(self):
        from google.rpc.status_pb2 import Status
        response = self.client.post("/v1/otlp/v1/traces", content=b"\xff",
                                    headers={"Authorization": f"Bearer {self.token}",
                                             "Content-Type": "application/x-protobuf"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.headers["content-type"], "application/x-protobuf")
        self.assertIn("malformed_protobuf", Status.FromString(response.content).message)
