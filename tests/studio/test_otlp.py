"""OTLP ingestion, validated against the REAL OpenTelemetry SDK/exporter (skipped if it is not installed)."""

import gzip
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone

from .helpers import HAVE_STUDIO, ROOT, StudioCase

HAVE_OTEL = bool(importlib.util.find_spec("opentelemetry.sdk")
                 and importlib.util.find_spec("opentelemetry.exporter.otlp.proto.http"))
needs_otel = unittest.skipUnless(HAVE_OTEL, "pip install opentelemetry-sdk opentelemetry-exporter-otlp-proto-http")

if HAVE_STUDIO:
    from agentfabric.studio import otlp


def real_protobuf(build):
    """Bytes produced by the real OpenTelemetry encoder for the spans ``build`` creates."""
    from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    memory = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": "unit-agent", "service.version": "v9"}))
    provider.add_span_processor(SimpleSpanProcessor(memory))
    build(provider.get_tracer("unit"))
    return encode_spans(memory.get_finished_spans()).SerializeToString()


def sample_trace(tracer):
    from opentelemetry.trace import Status, StatusCode
    with tracer.start_as_current_span("agent.run") as root:
        root.set_attribute("flag", True)
        root.set_attribute("count", 7)
        root.set_attribute("ratio", 0.5)
        root.set_attribute("tags", ["a", "b"])
        root.set_attribute("http.request.header.authorization", "Bearer abcdefghijklmnop1234")
        root.set_attribute("gen_ai.prompt.0.content", "secret customer text")
        with tracer.start_as_current_span("execute_tool lookup") as tool:
            tool.set_attribute("gen_ai.operation.name", "execute_tool")
            tool.set_attribute("gen_ai.tool.name", "lookup")
        with tracer.start_as_current_span("chat gpt") as llm:
            llm.set_attribute("gen_ai.operation.name", "chat")
        with tracer.start_as_current_span("execute_tool refund") as bad:
            bad.set_attribute("gen_ai.tool.name", "refund")
            bad.record_exception(RuntimeError("provider said no"))
            bad.set_status(Status(StatusCode.ERROR, "provider said no"))
        root.set_status(Status(StatusCode.ERROR, "failed"))


@unittest.skipUnless(HAVE_STUDIO and HAVE_OTEL, "needs the studio extra and the OpenTelemetry SDK")
class DecoderConformanceTests(unittest.TestCase):
    def test_decodes_what_the_real_exporter_encodes(self):
        spans = otlp.decode(real_protobuf(sample_trace), "application/x-protobuf")
        self.assertEqual(len(spans), 4)
        by_name = {s["name"]: s for s in spans}
        root = by_name["agent.run"]
        self.assertEqual(len(root["trace_id"]), 32)
        self.assertEqual(len(root["span_id"]), 16)
        self.assertEqual(root["parent_span_id"], "")
        self.assertEqual(root["resource"]["service.name"], "unit-agent")
        self.assertEqual(root["attributes"]["flag"], True)
        self.assertEqual(root["attributes"]["count"], 7)
        self.assertEqual(root["attributes"]["ratio"], 0.5)
        self.assertEqual(root["attributes"]["tags"], ["a", "b"])
        self.assertEqual(root["status_code"], 2)
        self.assertGreater(root["end_ns"], root["start_ns"])
        child = by_name["execute_tool lookup"]
        self.assertEqual(child["parent_span_id"], root["span_id"])
        self.assertEqual(child["trace_id"], root["trace_id"])
        bad = by_name["execute_tool refund"]
        self.assertEqual(bad["events"][0]["name"], "exception")
        self.assertEqual(bad["events"][0]["attributes"]["exception.type"], "RuntimeError")

    def test_gzip_and_malformed_inputs_are_handled_safely(self):
        data = real_protobuf(sample_trace)
        self.assertEqual(len(otlp.decode(gzip.compress(data), "application/x-protobuf", "gzip")), 4)
        for body, ctype, enc, code in [
            (data[:-5], "application/x-protobuf", None, "malformed_protobuf"),
            (b"\xff\xff\xff", "application/x-protobuf", None, "malformed_protobuf"),
            (b"not gzip", "application/x-protobuf", "gzip", "malformed_compression"),
            (gzip.compress(b"\0" * (otlp.MAX_DECOMPRESSED + 10)), "application/x-protobuf", "gzip", "decompressed_too_large"),
            (data, "text/plain", None, "unsupported_content_type"),
            (data, "application/x-protobuf", "br", "unsupported_encoding"),
            (b"[1,2]", "application/json", None, "malformed_json"),
        ]:
            with self.assertRaises(otlp.OtlpError, msg=code) as ctx:
                otlp.decode(body, ctype, enc)
            self.assertEqual(ctx.exception.code, code)

    def test_normalization_classifies_spans_redacts_and_withholds_content(self):
        events = otlp.to_events(otlp.decode(real_protobuf(sample_trace), "application/x-protobuf"))
        kinds = [e["kind"] for e in events]
        self.assertEqual(kinds.count("execution_started"), 1)
        self.assertEqual(kinds.count("execution_finished"), 1)
        self.assertEqual(kinds.count("error"), 2)  # the failed tool span and the failed root span
        finished = next(e for e in events if e["kind"] == "execution_finished")
        self.assertEqual(finished["payload"]["status"], "failed")
        classes = {e["payload"].get("span"): e["payload"].get("span_kind") for e in events if "span_kind" in e["payload"]}
        self.assertEqual(classes["execute_tool lookup"], "tool")
        self.assertEqual(classes["chat gpt"], "llm")
        self.assertEqual(classes["agent.run"], "span")
        blob = json.dumps(events)
        self.assertNotIn("abcdefghijklmnop1234", blob)
        self.assertNotIn("secret customer text", blob)
        self.assertIn("[content not stored]", blob)
        self.assertEqual({e["agent"] for e in events}, {"unit-agent"})
        self.assertEqual({e.get("revision") for e in events}, {"v9"})
        ids = [e["event_id"] for e in events]
        self.assertEqual(len(ids), len(set(ids)))  # stable, unique event ids

    def test_json_encoding_normalizes_to_the_same_events(self):
        spans = otlp.decode(real_protobuf(sample_trace), "application/x-protobuf")
        doc = {"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "unit-agent"}}]},
                                  "scopeSpans": [{"scope": {"name": "unit"}, "spans": [
                                      {"traceId": s["trace_id"], "spanId": s["span_id"], "parentSpanId": s["parent_span_id"],
                                       "name": s["name"], "startTimeUnixNano": str(s["start_ns"]), "endTimeUnixNano": str(s["end_ns"]),
                                       "status": {"code": s["status_code"]},
                                       "attributes": [{"key": "gen_ai.tool.name", "value": {"stringValue": "x"}}]} for s in spans]}]}]}
        decoded = otlp.decode(json.dumps(doc).encode(), "application/json")
        self.assertEqual(len(decoded), 4)
        self.assertEqual(decoded[0]["resource"]["service.name"], "unit-agent")
        self.assertEqual(len(otlp.to_events(decoded)), len(otlp.to_events(spans)))


@unittest.skipUnless(HAVE_STUDIO and HAVE_OTEL, "needs the studio extra and the OpenTelemetry SDK")
class OtlpApiTests(StudioCase):
    def setUp(self):
        super().setUp()
        created = self.post("/v1/connections", {"kind": "python_sdk", "name": "otel"}).json()
        self.token = created["ingest_token"]

    def send(self, data, *, ctype="application/x-protobuf", key=None, encoding=None):
        headers = {"Authorization": f"Bearer {key or self.token}", "Content-Type": ctype}
        if encoding:
            headers["Content-Encoding"] = encoding
        return self.client.post("/v1/otlp/v1/traces", content=data, headers=headers)

    def executions(self):
        return self.get("/v1/external-executions").json()["items"]

    def test_real_protobuf_is_accepted_stored_and_surfaces_a_failure(self):
        r = self.send(real_protobuf(sample_trace))
        self.assertEqual((r.status_code, r.content), (200, b""))
        (execution,) = self.executions()
        self.assertEqual((execution["status"], execution["agent"], execution["revision"]), ("failed", "unit-agent", "v9"))
        self.assertTrue(execution["has_error"] and execution["chain_verified"])
        detail = self.get(f"/v1/external-executions/{execution['id']}").json()
        self.assertNotIn("secret customer text", json.dumps(detail))
        self.assertNotIn("abcdefghijklmnop1234", json.dumps(detail))
        observed = [f for f in self.get("/v1/failures").json()["items"] if f["source_kind"] == "observed"]
        self.assertEqual(len(observed), 1)

    def test_duplicate_delivery_is_idempotent(self):
        data = real_protobuf(sample_trace)
        self.send(data)
        before = self.executions()[0]["event_count"]
        self.assertEqual(self.send(data).status_code, 200)
        self.assertEqual(self.send(gzip.compress(data), encoding="gzip").status_code, 200)
        self.assertEqual(self.executions()[0]["event_count"], before)

    def test_reordered_and_delayed_spans_are_kept_and_flagged(self):
        """Children first, root last, then a straggler after the root finished (all real exporter output)."""
        from opentelemetry.trace import Status, StatusCode
        batches = {}

        def build(tracer):
            ctx_root = tracer.start_span("agent.run")
            from opentelemetry import trace as t
            ctx = t.set_span_in_context(ctx_root)
            early = tracer.start_span("execute_tool early", context=ctx)
            early.set_attribute("gen_ai.tool.name", "early")
            early.end()
            batches["early_done"] = True
            ctx_root.set_status(Status(StatusCode.OK))
            ctx_root.end()
            late = tracer.start_span("execute_tool straggler", context=ctx)
            late.set_attribute("gen_ai.tool.name", "straggler")
            late.end()

        from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        memory = InMemorySpanExporter()
        provider = TracerProvider(resource=Resource.create({"service.name": "ordering"}))
        provider.add_span_processor(SimpleSpanProcessor(memory))
        build(provider.get_tracer("t"))
        by_name = {s.name: s for s in memory.get_finished_spans()}

        def wire(*names):
            return encode_spans([by_name[n] for n in names]).SerializeToString()

        self.assertEqual(self.send(wire("execute_tool early")).status_code, 200)  # children before the root
        mid = self.executions()[0]
        self.assertEqual(mid["status"], "running")  # nothing says it finished yet
        self.send(wire("agent.run"))
        done = self.executions()[0]
        self.assertEqual(done["status"], "succeeded")
        self.send(wire("execute_tool straggler"))  # arrives after the outcome
        final = self.executions()[0]
        self.assertEqual(final["status"], "succeeded")  # a late event never rewrites the outcome
        self.assertGreater(final["late_events"], 0)
        self.assertTrue(final["chain_verified"])

    def test_missing_root_span_is_reported_as_stale_not_hidden(self):
        from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        memory = InMemorySpanExporter()
        provider = TracerProvider(resource=Resource.create({"service.name": "lossy"}))
        provider.add_span_processor(SimpleSpanProcessor(memory))
        tracer = provider.get_tracer("t")
        from opentelemetry import trace as t
        root = tracer.start_span("agent.run")
        child = tracer.start_span("execute_tool x", context=t.set_span_in_context(root))
        child.end()  # the root never ends: its telemetry is lost
        self.send(encode_spans(memory.get_finished_spans()).SerializeToString())
        execution = self.executions()[0]
        self.assertEqual((execution["status"], execution["stale"]), ("running", False))
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        self.conn.execute("UPDATE external_executions SET updated_at=?", (old,))
        self.assertTrue(self.executions()[0]["stale"])

    def test_authentication_limits_and_bad_input(self):
        data = real_protobuf(sample_trace)
        self.assertEqual(self.client.post("/v1/otlp/v1/traces", content=data,
                                          headers={"Content-Type": "application/x-protobuf"}).status_code, 401)
        self.assertEqual(self.send(data, key=self.viewer_key).status_code, 403)  # a read key cannot write telemetry
        self.assertEqual(self.send(data[:-7]).status_code, 400)
        self.assertEqual(self.send(data, ctype="text/plain").status_code, 415)
        bomb = gzip.compress(b"\0" * (otlp.MAX_DECOMPRESSED + 10))
        self.assertEqual(self.send(bomb, encoding="gzip").status_code, 413)
        self.assertEqual(self.send(b"x" * (self.settings.max_body_bytes + 1)).status_code, 413)
        self.assertEqual(self.executions(), [])  # nothing from rejected requests

    def test_json_requests_are_accepted(self):
        now = time.time_ns()
        doc = {"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "json-agent"}}]},
                                  "scopeSpans": [{"spans": [{"traceId": "a" * 32, "spanId": "b" * 16, "name": "root",
                                                             "startTimeUnixNano": str(now), "endTimeUnixNano": str(now + 5_000_000),
                                                             "status": {"code": 1}}]}]}]}
        r = self.send(json.dumps(doc).encode(), ctype="application/json")
        self.assertEqual((r.status_code, r.content), (200, b"{}"))
        self.assertEqual(self.executions()[0]["status"], "succeeded")


@unittest.skipUnless(HAVE_STUDIO and HAVE_OTEL, "needs the studio extra and the OpenTelemetry SDK")
class RealExporterEndToEnd(StudioCase):
    def test_a_separate_otel_instrumented_agent_connects_and_appears_in_studio(self):
        """A process that knows nothing about AgentFabric, using stock OpenTelemetry, shows up with real events."""
        created = self.post("/v1/connections", {"kind": "python_sdk", "name": "otel-agent"}).json()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        server = subprocess.Popen([sys.executable, "-m", "agentfabric.studio", "serve", "--port", str(port),
                                   "--data-dir", str(self.data_dir)], cwd=ROOT,
                                  env=dict(os.environ, PYTHONPATH=str(ROOT)), stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (server.terminate(), server.wait(10)))
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        env = dict(os.environ, PYTHONPATH=str(ROOT), OTEL_SERVICE_NAME="support-agent-otel", AGENT_VERSION="otel-v1",
                   OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=f"http://127.0.0.1:{port}/v1/otlp/v1/traces",
                   OTEL_EXPORTER_OTLP_HEADERS=f"Authorization=Bearer {created['ingest_token']}")
        agent = subprocess.run([sys.executable, "-m", "examples.otel_agent"], cwd=ROOT, env=env, capture_output=True,
                               text=True, timeout=120)
        self.assertEqual(agent.returncode, 0, agent.stderr[-500:])
        self.assertIn("T-3 failed", agent.stdout)
        items = self.get("/v1/external-executions").json()["items"]
        self.assertEqual(len(items), 4)
        self.assertEqual(sorted(i["status"] for i in items), ["failed", "failed", "succeeded", "succeeded"])
        self.assertTrue(all(i["agent"] == "support-agent-otel" and i["revision"] == "otel-v1" and i["chain_verified"]
                            for i in items))
        failed = [i for i in items if i["status"] == "failed"]
        details = [self.get(f"/v1/external-executions/{i['id']}").json() for i in failed]
        errors = [json.dumps([e["payload"] for e in d["events"] if e["kind"] == "error"]) for d in details]
        self.assertTrue(any("still processing" in e for e in errors), "the refund failure is observed")
        self.assertTrue(any("not found" in e for e in errors), "the unknown-order failure is observed")
        detail = details[0]
        blob = json.dumps(self.get("/v1/external-executions").json()) + json.dumps(detail)
        self.assertNotIn("should-never-be-stored", blob)
        self.assertNotIn("please refund my order", blob)
        self.assertEqual(self.post(f"/v1/connections/{created['id']}/verify").json()["status"], "receiving")

        # The failure the OTel agent really had is an incident, and its recorded tool responses are usable fixtures.
        incident = next(i for i in self.get("/v1/incidents").json()["items"] if "still processing" in i["title"])
        self.assertEqual((incident["agent"], incident["tool"], incident["classification"]), ("support-agent-otel", "issue_refund", "tool"))
        case = self.post(f"/v1/incidents/{incident['id']}/repro-cases", {"name": "from-otel"}).json()
        self.assertGreaterEqual(case["tool_responses"], 1)
        from agentfabric.studio.incidents import build_fixtures, load_events
        row = self.conn.execute("SELECT * FROM external_executions WHERE id=?", (incident["representative_execution_id"],)).fetchone()
        lookup = build_fixtures(load_events(self.conn, row["id"]), row)["tool_responses"][0]
        self.assertEqual((lookup["tool"], lookup["args"], lookup["result"]), ("lookup_order", {"order_id": "A-102"}, ["processing", 7300]))


if __name__ == "__main__":
    unittest.main()
