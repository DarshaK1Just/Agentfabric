"""Reproduce the open-loop driver's timing against a local 20 ms reference server."""

import argparse
import json
import threading
from argparse import Namespace
from http.server import ThreadingHTTPServer
from pathlib import Path

from benchmarks.open_loop import run
from benchmarks.verify_open_loop import verify
from tests.test_open_loop_driver import ReferenceHandler, envelope


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--senders", type=int, default=4)
    parser.add_argument("--rate", type=float, default=100)
    parser.add_argument("--queue", type=int, default=100)
    parser.add_argument("--timeout", type=float, default=2)
    args = parser.parse_args()
    if args.out.exists():
        raise FileExistsError(args.out)
    args.out.mkdir(parents=True)
    corpus = args.out / "corpus.jsonl"
    corpus.write_text("".join(json.dumps(envelope(i)) + "\n" for i in range(args.count)))
    ReferenceHandler.stored = {}
    server = ThreadingHTTPServer(("127.0.0.1", 0), ReferenceHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        run(Namespace(url=url, ingest_token="reference", query_token="reference",
            corpus=corpus, out=args.out / "run", count=args.count, rate=args.rate, senders=args.senders,
            queue=args.queue, timeout=args.timeout, seed=0, query_rate=0, query_senders=0,
            ingest_path="/ingest", query_path="/trace/{trace_id}", environment=None))
        verify(Namespace(run=args.out / "run", corpus=corpus, url=url,
            query_token="reference", timeout=2, query_path="/trace/{trace_id}"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


if __name__ == "__main__":
    main()
