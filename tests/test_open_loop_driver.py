import contextlib
import json
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

try:
    from benchmarks.open_loop import run
    from benchmarks.verify_open_loop import verify
except ImportError:  # Core runtime CI intentionally has only the standard library.
    run = verify = None


def envelope(index):
    sid = f"{index + 1:016x}"
    tid = f"{index + 1:032x}"
    return {"resourceSpans": [{"resource": {"attributes": [
        {"key": "service.name", "value": {"stringValue": "reference"}}]},
        "scopeSpans": [{"scope": {"name": "validation"}, "spans": [{
            "traceId": tid, "spanId": sid, "name": "span", "startTimeUnixNano": "1",
            "endTimeUnixNano": "2"}]}]}]}


class ReferenceHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    stored = {}
    guard = threading.Lock()

    def log_message(self, *_):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        doc = json.loads(body)
        span = doc["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        time.sleep(.02)
        with self.guard:
            existing = next((item for item in self.stored.get(span["traceId"], [])
                             if item["spanId"] == span["spanId"]), None)
            if existing is None:
                self.stored.setdefault(span["traceId"], []).append(span)
            accepted = int(existing is None)
            duplicate = int(existing == span) if existing is not None else 0
            conflicting = int(existing is not None and existing != span)
        self.send_response(200)
        self.send_header("X-AgentFabric-Accepted-Spans", str(accepted))
        self.send_header("X-AgentFabric-Duplicate-Spans", str(duplicate))
        self.send_header("X-AgentFabric-Rejected-Spans", str(conflicting))
        self.send_header("X-AgentFabric-Conflicting-Spans", str(conflicting))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urlsplit(self.path)
        verify_path = parsed.path.endswith("/verify")
        tid = parsed.path.split("/")[-2 if verify_path else -1]
        with self.guard:
            spans = list(self.stored.get(tid, []))
        if not spans:
            self.send_error(404)
            return
        if verify_path:
            payload = {"integrity_verified": True, "checked_spans": len(spans)}
        else:
            after = int(parse_qs(parsed.query).get("after", ["0"])[0])
            selected = spans[after:after + 2]
            payload = {"integrity_verified": after == 0 and len(spans) <= 2,
                "page_integrity_verified": True, "watermark": len(spans),
                "next_after": after + len(selected) if after + len(selected) < len(spans) else None,
                "spans": [{"trace_id": tid, "span_id": span["spanId"],
                    "parent_span_id": None, "name": "span", "service_name": "reference",
                    "service_version": None, "start_ns": "1", "end_ns": "2",
                    "scope": {"name": "validation"}} for span in selected]}
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@unittest.skipIf(run is None, "optional benchmark dependencies unavailable")
class OpenLoopDriverTest(unittest.TestCase):
    def test_resource_stop_records_planned_but_unoffered_requests(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            corpus = base / "corpus.jsonl"
            corpus.write_text(json.dumps(envelope(0)) + "\n")
            stop_file = base / "stop.json"
            stop_file.write_text('{"reason":"disk_below_guard"}\n')
            args = Namespace(url="http://127.0.0.1:1", ingest_token="local", query_token="",
                corpus=corpus, out=base / "run", count=1, rate=40, senders=1,
                queue=1, timeout=1, seed=0, query_rate=0, query_senders=0,
                ingest_path="/ingest", query_path="/trace/{trace_id}", stop_file=stop_file)
            run(args)
            report = json.loads((args.out / "summary.json").read_text())
            self.assertEqual(report["planned_count"], 1)
            self.assertEqual(report["counts"]["scheduled"], 0)
            self.assertIn("disk_below_guard", report["stop_reason"])

    def test_concurrent_arrivals_and_post_run_verification(self):
        ReferenceHandler.stored = {}
        server = ThreadingHTTPServer(("127.0.0.1", 0), ReferenceHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                corpus = base / "corpus.jsonl"
                corpus.write_text("".join(json.dumps(envelope(i)) + "\n" for i in range(50)))
                url = f"http://127.0.0.1:{server.server_port}"
                args = Namespace(url=url, ingest_token="local", query_token="local",
                    corpus=corpus, out=base / "run", count=50, rate=100, senders=4,
                    queue=50, timeout=2, seed=7, query_rate=0, query_senders=0,
                    ingest_path="/ingest", query_path="/trace/{trace_id}")
                run(args)
                report = json.loads((args.out / "summary.json").read_text())
                self.assertEqual(report["source"], report["source_at_end"])
                self.assertFalse(report["source_changed_during_run"])
                self.assertEqual(report["counts"]["scheduled"], 50)
                self.assertEqual(report["counts"]["accepted"], 50)
                self.assertEqual(report["counts"]["unsent"], 0)
                self.assertLess(report["ingest_schedule_delay"]["p95_ms"], 100)
                self.assertGreater(report["ingest_request"]["p50_ms"], 18)
                self.assertEqual(len((args.out / "requests.jsonl").read_text().splitlines()), 50)
                first = json.loads((args.out / "requests.jsonl").read_text().splitlines()[0])
                self.assertEqual(first["request_id"], f"afbench-ingest-{first['index']}")
                self.assertLessEqual(first["scheduled_monotonic_ns"], first["enqueued_monotonic_ns"])
                self.assertLessEqual(first["enqueued_monotonic_ns"], first["sent_monotonic_ns"])
                self.assertLess(first["sent_monotonic_ns"], first["ended_monotonic_ns"])
                self.assertGreater(first["sent_unix_ns"], 1_000_000_000_000_000_000)
                verify(Namespace(run=args.out, corpus=corpus, url=url, query_token="local",
                                 timeout=2, query_path="/trace/{trace_id}"))
                check = json.loads((args.out / "verification.json").read_text())
                self.assertEqual(check["readback_verified_spans"], 50)
                self.assertEqual(check["mismatches"], 0)
                args.out = base / "query_run"
                args.lane = "query"
                args.query_rate = 100
                args.query_senders = 4
                run(args)
                query_report = json.loads((args.out / "summary.json").read_text())
                self.assertEqual(query_report["counts"]["scheduled"], 0)
                query_rows = [json.loads(line) for line in (args.out / "requests.jsonl").read_text().splitlines()]
                self.assertEqual(len(query_rows), 50)
                self.assertTrue(all(row["status"] == 200 for row in query_rows))
                self.assertTrue(all(row["request_id"].startswith("afbench-query-") for row in query_rows))
                args.out = base / "tail_limited_run"
                args.lane = "ingest"
                args.rate = 1000
                args.senders = 1
                args.query_rate = 0
                args.max_tail_s = .01
                run(args)
                tail_counts = json.loads((args.out / "summary.json").read_text())["counts"]
                self.assertEqual(tail_counts["scheduled"], tail_counts["sent"] + tail_counts["unsent"])
                self.assertGreater(tail_counts["unsent"], 0)
                new_corpus = base / "new_corpus.jsonl"
                new_corpus.write_text("".join(json.dumps(envelope(i)) + "\n" for i in range(50, 100)))
                args.out = base / "mixed_run"
                args.corpus = new_corpus
                args.query_corpus = corpus
                args.lane = "mixed"
                args.rate = 100
                args.senders = 4
                args.query_rate = 100
                args.query_senders = 4
                args.max_tail_s = 30
                run(args)
                mixed = json.loads((args.out / "summary.json").read_text())
                self.assertEqual(mixed["counts"]["accepted"], 50)
                self.assertEqual(mixed["query_counts"]["successful"], 50)
                args.out = base / "source_changed_run"
                with mock.patch("benchmarks.open_loop.git_identity", side_effect=[
                    {"commit": "before", "dirty": False}, {"commit": "after", "dirty": False}]):
                    run(args)
                changed = json.loads((args.out / "summary.json").read_text())
                self.assertEqual(changed["source"]["commit"], "before")
                self.assertEqual(changed["source_at_end"]["commit"], "after")
                self.assertEqual(changed["qualification"], "SOURCE_CHANGED")
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_paged_multi_envelope_trace(self):
        ReferenceHandler.stored = {}
        server = ThreadingHTTPServer(("127.0.0.1", 0), ReferenceHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                docs = [envelope(i) for i in range(3)]
                for doc in docs:
                    doc["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["traceId"] = "a" * 32
                corpus = base / "corpus.jsonl"
                corpus.write_text("".join(json.dumps(doc) + "\n" for doc in docs))
                url = f"http://127.0.0.1:{server.server_port}"
                run(Namespace(url=url, ingest_token="local", query_token="local",
                    corpus=corpus, out=base / "run", count=3, rate=10, senders=1,
                    queue=3, timeout=2, seed=0, query_rate=0, query_senders=0,
                    ingest_path="/ingest", query_path="/trace/{trace_id}", environment=None))
                verify(Namespace(run=base / "run", corpus=corpus, url=url,
                    query_token="local", timeout=2, query_path="/trace/{trace_id}"))
                check = json.loads((base / "run" / "verification.json").read_text())
                self.assertEqual(check["readback_verified_spans"], 3)
                rows = (base / "run" / "readbacks.jsonl").read_text().splitlines()
                self.assertEqual(len(rows), 1)
                self.assertEqual(json.loads(rows[0])["pages"], 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_duplicate_and_conflicting_offers_are_counted(self):
        ReferenceHandler.stored = {}
        server = ThreadingHTTPServer(("127.0.0.1", 0), ReferenceHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                first = envelope(0)
                duplicate = json.loads(json.dumps(first))
                conflict = json.loads(json.dumps(first))
                conflict["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["name"] = "different"
                corpus = base / "corpus.jsonl"
                corpus.write_text("".join(json.dumps(doc) + "\n" for doc in (first, duplicate, conflict)))
                url = f"http://127.0.0.1:{server.server_port}"
                run(Namespace(url=url, ingest_token="local", query_token="local",
                    corpus=corpus, out=base / "run", count=3, rate=10, senders=1,
                    queue=3, timeout=2, seed=0, query_rate=0, query_senders=0,
                    ingest_path="/ingest", query_path="/trace/{trace_id}", environment=None))
                counts = json.loads((base / "run" / "summary.json").read_text())["counts"]
                self.assertEqual((counts["accepted"], counts["duplicated"], counts["rejected"], counts["conflicting"]),
                                 (1, 1, 1, 1))
                verify(Namespace(run=base / "run", corpus=corpus, url=url,
                    query_token="local", timeout=2, query_path="/trace/{trace_id}"))
                result = json.loads((base / "run" / "verification.json").read_text())
                self.assertEqual(result["readback_verified_spans"], 1)
                self.assertEqual(result["mismatches"], 0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
