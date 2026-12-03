"""Post-run exhaustive OTLP readback; never runs in the arrival scheduler."""

import argparse
import json
import os
from pathlib import Path

import httpx

from benchmarks.open_loop import documents, sha256, source_spans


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
    verified = acknowledged_verified = unacknowledged_visible = mismatched = missing = 0
    with httpx.Client(base_url=args.url, timeout=args.timeout) as client, out.open("w") as sink:
        for index, doc in enumerate(documents(args.corpus, summary["config"]["count"])):
            if index not in requests:
                continue
            request = requests[index]
            expected = source_spans(doc)
            trace_id = next(iter(expected.values()))["trace_id"]
            try:
                response = client.get(args.query_path.format(trace_id=trace_id),
                    headers={"Authorization": f"Bearer {args.query_token}"})
                if response.status_code != 200:
                    raise ValueError(f"HTTP {response.status_code}")
                view = response.json()
                observed = {span["span_id"]: span for span in view["spans"]}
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
                    if view.get("integrity_verified") is True and not any(item.startswith(sid + ":") for item in errors):
                        verified += 1
                        if request["sent"] and request["status"] == 200:
                            acknowledged_verified += 1
                        else:
                            unacknowledged_visible += 1
                errors.extend(sid + ":unexpected" for sid in set(observed) - set(expected))
                if view.get("integrity_verified") is not True:
                    errors.append("integrity_not_verified")
                mismatched += len(errors)
                row = {"index": index, "trace_id": trace_id, "status": 200,
                       "request_sent": request["sent"], "request_status": request.get("status"),
                       "expected_spans": len(expected), "observed_spans": len(observed),
                       "integrity_verified": view.get("integrity_verified"), "errors": errors}
            except (httpx.RequestError, ValueError, KeyError) as exc:
                missing += len(expected)
                row = {"index": index, "trace_id": trace_id, "status": 0,
                       "request_sent": request["sent"], "request_status": request.get("status"),
                       "expected_spans": len(expected), "errors": [type(exc).__name__ + ":" + str(exc)[:100]]}
            sink.write(json.dumps(row, separators=(",", ":")) + "\n")
    result = {"acknowledged_requests": sum(x["sent"] and x.get("status") == 200 for x in requests.values()),
              "acknowledged_spans": summary["counts"]["accepted"],
              "readback_verified_spans": verified,
              "acknowledged_verified_spans": acknowledged_verified,
              "unacknowledged_visible_spans": unacknowledged_visible,
              "missing_spans": missing,
              "mismatches": mismatched, "readbacks_sha256": sha256(out)}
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
