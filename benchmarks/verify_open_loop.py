"""Post-run exhaustive OTLP readback; never runs in the arrival scheduler."""

import argparse
import json
import os
import time
from pathlib import Path

import httpx

from benchmarks.open_loop import documents, sha256, source_spans, summary as latency_summary


def verify(args):
    summary = json.loads((args.run / "summary.json").read_text())
    if sha256(args.corpus) != summary["dataset_sha256"]:
        raise ValueError("dataset differs from ingestion run")
    requests = {}
    with (args.run / "requests.jsonl").open() as stream:
        for line in stream:
            row = json.loads(line)
            if row["lane"] == "ingest":
                requests[row["index"]] = row
    out = args.run / "readbacks.jsonl"
    if out.exists():
        raise FileExistsError(out)
    expected_by_trace = {}
    offers_by_span = {}
    for index, doc in enumerate(documents(args.corpus, summary["config"]["count"])):
        if index not in requests:
            continue
        for sid, span in source_spans(doc).items():
            trace_id = span["trace_id"]
            expected_by_trace.setdefault(trace_id, {}).setdefault(sid, span)
            offers_by_span.setdefault((trace_id, sid), []).append(index)
    verified = acknowledged_verified = unacknowledged_visible = mismatched = missing = 0
    readback_latencies = []
    with httpx.Client(base_url=args.url, timeout=args.timeout) as client, out.open("w") as sink:
        for trace_id, expected in expected_by_trace.items():
            read_started = time.monotonic()
            try:
                path = args.query_path.format(trace_id=trace_id)
                headers = {"Authorization": f"Bearer {args.query_token}"}
                observed = {}
                watermark = next_after = None
                pages = 0
                intact = True
                while True:
                    params = {"after": next_after, "watermark": watermark} if next_after is not None else None
                    response = client.get(path, headers=headers, params=params)
                    if response.status_code != 200:
                        raise ValueError(f"HTTP {response.status_code}")
                    view = response.json()
                    pages += 1
                    if pages > 100000:
                        raise ValueError("pagination_limit")
                    if watermark is None:
                        watermark = view.get("watermark")
                    elif view.get("watermark") != watermark:
                        raise ValueError("watermark_changed")
                    intact = intact and view.get("page_integrity_verified", view.get("integrity_verified")) is True
                    for span in view["spans"]:
                        sid = span["span_id"]
                        if sid in observed:
                            raise ValueError("duplicate_page_span:" + sid)
                        observed[sid] = span
                    next_after = view.get("next_after")
                    if next_after is None:
                        break
                if watermark is not None:
                    check = client.get(path + "/verify", headers=headers)
                    if check.status_code != 200 or check.json().get("integrity_verified") is not True:
                        intact = False
                errors = []
                for sid, original in expected.items():
                    stored = observed.get(sid)
                    if stored is None:
                        errors.append(sid + ":missing")
                        missing += 1
                        continue
                    for key in ("trace_id", "span_id", "parent_span_id", "name",
                                "service_name", "service_version", "start_ns", "end_ns"):
                        if stored.get(key) != original[key]:
                            errors.append(sid + ":" + key)
                    if stored.get("scope", {}).get("name") != original["scope_name"]:
                        errors.append(sid + ":scope")
                    if intact and not any(item.startswith(sid + ":") for item in errors):
                        verified += 1
                        offers = [requests[index] for index in offers_by_span[(trace_id, sid)]]
                        if any(offer["sent"] and offer.get("status") == 200 for offer in offers):
                            acknowledged_verified += 1
                        else:
                            unacknowledged_visible += 1
                errors.extend(sid + ":unexpected" for sid in set(observed) - set(expected))
                if not intact:
                    errors.append("integrity_not_verified")
                mismatched += len(errors)
                row = {"trace_id": trace_id, "status": 200, "pages": pages,
                       "watermark": watermark,
                       "expected_spans": len(expected), "observed_spans": len(observed),
                       "integrity_verified": intact, "errors": errors}
            except (httpx.RequestError, ValueError, KeyError) as exc:
                missing += len(expected)
                row = {"trace_id": trace_id, "status": 0,
                       "expected_spans": len(expected), "errors": [type(exc).__name__ + ":" + str(exc)[:100]]}
            row["readback_ms"] = round((time.monotonic() - read_started) * 1000, 3)
            readback_latencies.append(row["readback_ms"])
            sink.write(json.dumps(row, separators=(",", ":")) + "\n")
    result = {"acknowledged_requests": sum(x["sent"] and x.get("status") == 200 for x in requests.values()),
              "acknowledged_spans": summary["counts"]["accepted"],
              "readback_verified_spans": verified,
              "acknowledged_verified_spans": acknowledged_verified,
              "unacknowledged_visible_spans": unacknowledged_visible,
              "missing_spans": missing,
              "mismatches": mismatched,
              "readback_request": latency_summary(readback_latencies),
              "readbacks_sha256": sha256(out)}
    (args.run / "verification.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--query-token-env", default="AF_BENCH_QUERY_TOKEN")
    parser.add_argument("--timeout", type=float, default=5)
    parser.add_argument("--query-path", default="/v1/telemetry/traces/{trace_id}")
    args = parser.parse_args()
    args.query_token = os.environ[args.query_token_env]
    verify(args)
