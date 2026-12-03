import contextlib
import json
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from benchmarks.open_loop import run
from benchmarks.verify_open_loop import verify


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
            self.stored[span["traceId"]] = span
        self.send_response(200)
        self.send_header("X-AgentFabric-Accepted-Spans", "1")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        tid = self.path.rsplit("/", 1)[-1]
        with self.guard:
            span = self.stored.get(tid)
        if not span:
            self.send_error(404)
            return
        body = json.dumps({"integrity_verified": True, "spans": [{
            "trace_id": tid, "span_id": span["spanId"], "parent_span_id": None,
            "name": "span", "service_name": "reference", "service_version": None,
            "start_ns": "1", "end_ns": "2", "scope": {"name": "validation"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class OpenLoopDriverTest(unittest.TestCase):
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
                self.assertEqual(report["counts"]["scheduled"], 50)
                self.assertEqual(report["counts"]["accepted"], 50)
                self.assertEqual(report["counts"]["unsent"], 0)
                self.assertLess(report["ingest_schedule_delay"]["p95_ms"], 100)
                self.assertGreater(report["ingest_request"]["p50_ms"], 18)
                self.assertEqual(len((args.out / "requests.jsonl").read_text().splitlines()), 50)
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
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
