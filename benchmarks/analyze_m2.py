"""Summarize bounded ingest trial directories without suppressing bad trials."""

import argparse
import json
import statistics
from collections import defaultdict
from pathlib import Path


def analyze(paths):
    rows = []
    for path in paths:
        summary = json.loads((path / "workload" / "summary.json").read_text())
        resource = json.loads((path / "resource.json").read_text())
        verification_file = path / "workload" / "verification.json"
        verification = json.loads(verification_file.read_text()) if verification_file.exists() else None
        preload_file = path / "query_preload.json"
        preload = json.loads(preload_file.read_text()) if preload_file.exists() else None
        config, counts = summary["config"], summary["counts"]
        lane = config["lane"]
        reasons = []
        if summary["source"]["dirty"]:
            reasons.append("dirty_source")
        if summary["missing_environment_fields"]:
            reasons.append("missing_environment_metadata")
        if lane == "query":
            q = summary["query_counts"]
            if q["successful"] != q["scheduled"]:
                reasons.append("query_failure_or_unsent")
        else:
            if lane == "mixed" and summary["query_counts"]["successful"] != summary["query_counts"]["scheduled"]:
                reasons.append("mixed_query_failure_or_unsent")
            if counts["sent"] + counts["unsent"] != counts["scheduled"]:
                reasons.append("unaccounted_offer")
            if counts["unsent"] or counts["timed_out"] or counts["rejected"]:
                reasons.append("unsuccessful_ingestion")
            if counts["accepted"] + counts["duplicated"] + counts["rejected"] != counts["offered_spans"]:
                reasons.append("span_count_mismatch")
            if not verification or verification["readback_verified_spans"] != counts["accepted"]:
                reasons.append("readback_mismatch")
            if resource["stored_spans"] != counts["accepted"] + ((preload or {}).get("accepted_spans", 0)):
                reasons.append("database_count_mismatch")
        duration = summary["elapsed_s"]
        goodput = ((verification or {}).get("acknowledged_verified_spans", 0) if lane != "query"
                   else summary["query_counts"]["successful"]) / duration if duration > 0 else 0
        rows.append({"path": str(path), "source": summary["source"],
            "dataset_sha256": summary["dataset_sha256"], "storage_kind": resource["storage_kind"],
            "query_dataset_sha256": summary.get("query_dataset_sha256"),
            "lane": lane, "offered_rate": config["query_rate"] if lane == "query" else config["rate"],
            "request_count": config["count"],
            "senders": config["query_senders"] if lane == "query" else config["senders"],
            "rate_limits": summary["environment"].get("rate_limits"),
            "db_settings": summary["environment"].get("db_settings"),
            "counts": counts, "query_counts": summary["query_counts"],
            "ingest_request": summary["ingest_request"], "ingest_schedule_delay": summary["ingest_schedule_delay"],
            "query_request": summary["query_request"], "goodput_per_s": round(goodput, 3),
            "schema_bytes": resource["schema_bytes"], "wal_bytes_delta_host": resource["wal_bytes_delta_host"],
            "api_cpu_seconds": resource["api_cpu_seconds"], "api_rss_bytes": resource["api_rss_bytes"],
            "verification": verification, "qualification": "QUALIFIED" if not reasons else "UNQUALIFIED",
            "query_preload": preload,
            "reasons": reasons})
    groups = defaultdict(list)
    for row in rows:
        key = (row["source"]["commit"], row["dataset_sha256"], row["query_dataset_sha256"], row["storage_kind"],
               row["lane"], row["offered_rate"], row["senders"], row["request_count"],
               row["rate_limits"], json.dumps(row["db_settings"], sort_keys=True))
        groups[key].append(row)
    comparisons = []
    for key, group in groups.items():
        qualified = [row for row in group if row["qualification"] == "QUALIFIED"]
        latency_key = "query_request" if key[4] == "query" else "ingest_request"
        comparisons.append({"key": key, "trials": len(group), "qualified_trials": len(qualified),
            "claim_ready": len(group) >= 3 and len(qualified) == len(group),
            "median_p95_ms": statistics.median(row[latency_key]["p95_ms"] for row in qualified)
                if qualified else None,
            "median_goodput_per_s": statistics.median(row["goodput_per_s"] for row in qualified)
                if qualified else None})
    return {"trials": rows, "comparisons": comparisons}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists():
        raise FileExistsError(args.out)
    args.out.write_text(json.dumps(analyze(args.paths), indent=2) + "\n")
