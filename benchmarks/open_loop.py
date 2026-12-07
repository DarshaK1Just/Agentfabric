"""Bounded, revision-bound OTLP load driver. Synthetic/disposable systems only.

Ingestion and query senders own separate queues and connections. Verification is
intentionally a separate invocation after traffic stops. JSONL preserves every
scheduled request, including unsent and failed requests.
"""

import argparse
import gzip
import hashlib
import json
import math
import os
import platform
import queue
import subprocess
import threading
import time
from pathlib import Path

import httpx
import psutil


def git_identity():
    root = Path(__file__).resolve().parents[1]
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=root))
    return {"commit": commit, "dirty": dirty}


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def percentile(values, q):
    if not values:
        return None
    values = sorted(values)
    pos = (len(values) - 1) * q
    lo = math.floor(pos)
    return round(values[lo] + (values[math.ceil(pos)] - values[lo]) * (pos - lo), 3)


def summary(values):
    return {f"p{label}_ms": percentile(values, q) for label, q in
            (("50", .5), ("95", .95), ("99", .99), ("99_9", .999))} | {
            "max_ms": round(max(values), 3) if values else None}


def source_spans(doc):
    result = {}
    for resource in doc["resourceSpans"]:
        attributes = {item["key"]: next(iter(item["value"].values()))
                      for item in resource["resource"].get("attributes", [])}
        for scope in resource["scopeSpans"]:
            for span in scope["spans"]:
                result[span["spanId"].lower()] = {
                    "trace_id": span["traceId"].lower(),
                    "span_id": span["spanId"].lower(),
                    "parent_span_id": span.get("parentSpanId", "").lower() or None,
                    "name": span["name"],
                    "service_name": attributes.get("service.name", "unknown-service"),
                    "service_version": attributes.get("service.version"),
                    "start_ns": str(span["startTimeUnixNano"]),
                    "end_ns": str(span.get("endTimeUnixNano") or span["startTimeUnixNano"]),
                    "scope_name": (scope.get("scope") or {}).get("name", ""),
                }
    return result


def documents(path, count):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt") as stream:
        for index in range(count):
            line = stream.readline()
            if not line:
                raise ValueError(f"corpus ended at record {index}; requested {count}")
            yield json.loads(line)


def run(args):
    if not (1 <= args.count <= 100000 and 0 < args.rate <= 10000 and
            1 <= args.senders <= 128 and 1 <= args.queue <= 100000 and
            0 < args.timeout <= 60 and 0 <= args.query_rate <= 10000):
        raise ValueError("count/rate/senders/queue/timeout out of bounded range")
    lane = getattr(args, "lane", "ingest")
    if lane not in ("ingest", "query", "mixed") or (lane != "ingest" and args.query_rate <= 0):
        raise ValueError("query and mixed lanes require positive query rate")
    if lane != "ingest" and not 1 <= args.query_senders <= 128:
        raise ValueError("query and mixed lanes require 1..128 query senders")
    if not 0 < getattr(args, "max_tail_s", 30) <= 300:
        raise ValueError("max tail must be within 0..300 seconds")
    if args.out.exists():
        raise FileExistsError(args.out)
    source_at_start = git_identity()
    args.out.mkdir(parents=True)
    raw_path = args.out / "requests.jsonl"
    lock = threading.Lock()
    records = []  # bounded to 100K for exact tail quantiles; raw file is authoritative
    jobs = queue.Queue(maxsize=args.queue)
    query_jobs = queue.Queue(maxsize=args.queue)
    stop = object()
    producer_errors = []
    stop_reason = []
    stop_file = getattr(args, "stop_file", None)

    def stopped():
        if stop_file and stop_file.exists():
            stop_reason.append(stop_file.read_text()[:500])
            return True
        return False
    driver_process = psutil.Process()
    driver_cpu_before = driver_process.cpu_times()
    driver_rss_before = driver_process.memory_info().rss
    driver_peak_rss = [driver_rss_before]
    monitor_done = threading.Event()

    def sample_driver():
        while not monitor_done.wait(.05):
            driver_peak_rss[0] = max(driver_peak_rss[0], driver_process.memory_info().rss)

    monitor = threading.Thread(target=sample_driver, daemon=True)
    monitor.start()
    clock_anchor_monotonic_ns = time.monotonic_ns()
    clock_anchor_unix_ns = time.time_ns()
    start_monotonic_ns = clock_anchor_monotonic_ns + 100_000_000
    start = start_monotonic_ns / 1_000_000_000

    def scheduled_clocks(index, rate):
        monotonic_ns = start_monotonic_ns + round(index / rate * 1_000_000_000)
        return monotonic_ns, clock_anchor_unix_ns + monotonic_ns - clock_anchor_monotonic_ns
    counts = {"scheduled": 0, "sent": 0, "accepted": 0, "duplicated": 0,
              "rejected": 0, "conflicting": 0, "timed_out": 0, "unsent": 0, "offered_spans": 0}

    def emit(row):
        with lock:
            raw.write(json.dumps(row, separators=(",", ":")) + "\n")
            records.append(row)
            if row["lane"] == "ingest":
                counts["sent" if row["sent"] else "unsent"] += 1
                counts["accepted"] += row.get("accepted", 0)
                counts["duplicated"] += row.get("duplicated", 0)
                counts["rejected"] += row.get("rejected", 0)
                counts["conflicting"] += row.get("conflicting", 0)
                counts["timed_out"] += int(row.get("error") in ("ReadTimeout", "ConnectTimeout", "PoolTimeout"))

    def sender(work, lane):
        with httpx.Client(base_url=args.url, timeout=args.timeout,
                          limits=httpx.Limits(max_connections=1, max_keepalive_connections=1)) as client:
            while True:
                item = work.get()
                if item is stop:
                    work.task_done()
                    break
                index, scheduled, body, trace_id, offered, enqueued_monotonic_ns, enqueued_unix_ns = item
                scheduled_monotonic_ns, scheduled_unix_ns = scheduled_clocks(index, args.rate if lane == "ingest" else args.query_rate)
                sent_monotonic_ns, sent_unix_ns = time.monotonic_ns(), time.time_ns()
                sent = sent_monotonic_ns / 1_000_000_000
                try:
                    headers = {"Authorization": f"Bearer {args.ingest_token if lane == 'ingest' else args.query_token}",
                               "X-Request-Id": f"afbench-{lane}-{index}"}
                    if lane == "ingest":
                        response = client.post(args.ingest_path, content=body,
                            headers={**headers, "Content-Type": "application/json"})
                    else:
                        response = client.get(args.query_path.format(trace_id=trace_id),
                            headers=headers)
                    status, error = response.status_code, None
                    accepted = int(response.headers.get("X-AgentFabric-Accepted-Spans", 0))
                    duplicated = int(response.headers.get("X-AgentFabric-Duplicate-Spans", 0))
                    rejected = int(response.headers.get("X-AgentFabric-Rejected-Spans", 0))
                    conflicting = int(response.headers.get("X-AgentFabric-Conflicting-Spans", 0))
                except httpx.RequestError as exc:
                    status, error, accepted, duplicated, rejected, conflicting = 0, type(exc).__name__, 0, 0, 0, 0
                ended_monotonic_ns, ended_unix_ns = time.monotonic_ns(), time.time_ns()
                ended = ended_monotonic_ns / 1_000_000_000
                emit({"lane": lane, "index": index, "trace_id": trace_id,
                      "request_id": f"afbench-{lane}-{index}",
                      "offered_spans": offered if lane == "ingest" else 0,
                      "sent": True, "status": status, "error": error,
                      "accepted": accepted, "duplicated": duplicated, "rejected": rejected,
                      "conflicting": conflicting,
                      "scheduled_unix_ns": scheduled_unix_ns,
                      "scheduled_monotonic_ns": scheduled_monotonic_ns,
                      "enqueued_unix_ns": enqueued_unix_ns,
                      "enqueued_monotonic_ns": enqueued_monotonic_ns,
                      "sent_unix_ns": sent_unix_ns,
                      "sent_monotonic_ns": sent_monotonic_ns,
                      "ended_unix_ns": ended_unix_ns,
                      "ended_monotonic_ns": ended_monotonic_ns,
                      "schedule_delay_ms": round((sent - scheduled) * 1000, 3),
                      "request_ms": round((ended - sent) * 1000, 3),
                      "scheduled_to_response_ms": round((ended - scheduled) * 1000, 3)})
                work.task_done()

    ingest_workers = args.senders if lane != "query" else 0
    query_workers = args.query_senders if lane != "ingest" else 0
    threads = [threading.Thread(target=sender, args=(jobs, "ingest"), daemon=True)
               for _ in range(ingest_workers)]
    threads += [threading.Thread(target=sender, args=(query_jobs, "query"), daemon=True)
                for _ in range(query_workers)]

    def produce_queries():
        try:
            query_corpus = getattr(args, "query_corpus", None) or args.corpus
            for index, doc in enumerate(documents(query_corpus, args.count)):
                if stopped():
                    break
                scheduled = start + index / args.query_rate
                scheduled_monotonic_ns, scheduled_unix_ns = scheduled_clocks(index, args.query_rate)
                delay = scheduled - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                trace_id = next(iter(source_spans(doc).values()))["trace_id"]
                try:
                    enqueued_monotonic_ns, enqueued_unix_ns = time.monotonic_ns(), time.time_ns()
                    query_jobs.put_nowait((index, scheduled, None, trace_id, 0,
                                           enqueued_monotonic_ns, enqueued_unix_ns))
                except queue.Full:
                    emit({"lane": "query", "index": index, "trace_id": trace_id,
                          "sent": False, "error": "driver_queue_full",
                          "producer_monotonic_ns": time.monotonic_ns(),
                          "producer_unix_ns": time.time_ns(),
                          "scheduled_unix_ns": scheduled_unix_ns,
                          "scheduled_monotonic_ns": scheduled_monotonic_ns})
        except Exception as exc:
            producer_errors.append(exc)

    with raw_path.open("w", buffering=1024 * 1024) as raw:
        for thread in threads:
            thread.start()
        query_producer = threading.Thread(target=produce_queries, daemon=True) if lane != "ingest" else None
        if query_producer:
            query_producer.start()
        try:
            for index, doc in enumerate(documents(args.corpus, args.count) if lane != "query" else ()):
                if stopped():
                    break
                scheduled = start + index / args.rate
                scheduled_monotonic_ns, scheduled_unix_ns = scheduled_clocks(index, args.rate)
                delay = scheduled - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                spans = source_spans(doc)
                trace_id = next(iter(spans.values()))["trace_id"]
                body = json.dumps(doc, separators=(",", ":")).encode()
                counts["scheduled"] += 1
                counts["offered_spans"] += len(spans)
                try:
                    enqueued_monotonic_ns, enqueued_unix_ns = time.monotonic_ns(), time.time_ns()
                    jobs.put_nowait((index, scheduled, body, trace_id, len(spans),
                                     enqueued_monotonic_ns, enqueued_unix_ns))
                except queue.Full:
                    emit({"lane": "ingest", "index": index, "trace_id": trace_id,
                          "offered_spans": len(spans), "sent": False, "error": "driver_queue_full",
                          "producer_monotonic_ns": time.monotonic_ns(),
                          "producer_unix_ns": time.time_ns(),
                          "scheduled_unix_ns": scheduled_unix_ns,
                          "scheduled_monotonic_ns": scheduled_monotonic_ns,
                          "accepted": 0, "duplicated": 0, "rejected": 0})
        finally:
            if query_producer:
                query_producer.join()
            tail_deadline = time.monotonic() + getattr(args, "max_tail_s", 30)
            while (jobs.unfinished_tasks or query_jobs.unfinished_tasks) and time.monotonic() < tail_deadline:
                time.sleep(.01)
            for work, work_lane in ((jobs, "ingest"), (query_jobs, "query")):
                while True:
                    try:
                        index, scheduled, body, trace_id, offered, enqueued_monotonic_ns, enqueued_unix_ns = work.get_nowait()
                    except queue.Empty:
                        break
                    emit({"lane": work_lane, "index": index, "trace_id": trace_id,
                          "offered_spans": offered, "sent": False,
                          "scheduled_unix_ns": scheduled_clocks(index, args.rate if work_lane == "ingest" else args.query_rate)[1],
                          "scheduled_monotonic_ns": scheduled_clocks(index, args.rate if work_lane == "ingest" else args.query_rate)[0],
                          "enqueued_monotonic_ns": enqueued_monotonic_ns,
                          "enqueued_unix_ns": enqueued_unix_ns,
                          "error": "driver_tail_limit", "accepted": 0,
                          "duplicated": 0, "rejected": 0, "conflicting": 0})
                    work.task_done()
            for _ in range(ingest_workers):
                jobs.put(stop)
            for _ in range(query_workers):
                query_jobs.put(stop)
            jobs.join()
            query_jobs.join()
            for thread in threads:
                thread.join()
    if producer_errors:
        raise producer_errors[0]
    monitor_done.set()
    monitor.join()
    driver_cpu_after = driver_process.cpu_times()
    driver_peak_rss[0] = max(driver_peak_rss[0], driver_process.memory_info().rss)
    elapsed = time.monotonic() - start
    ingest = [row for row in records if row["lane"] == "ingest" and row["sent"]]
    queries = [row for row in records if row["lane"] == "query" and row["sent"]]
    environment = json.loads(args.environment.read_text()) if getattr(args, "environment", None) else {}
    required_environment = ("db_version", "db_settings", "durability", "storage_kind",
                            "api_workers", "workers", "connection_pools", "rate_limits",
                            "warmup_s", "measurement_s", "competing_workloads")
    missing_environment = [key for key in required_environment if environment.get(key) is None]
    query_counts = {"scheduled": len([row for row in records if row["lane"] == "query"]),
                    "sent": len(queries),
                    "successful": sum(row["status"] == 200 for row in queries),
                    "failed": sum(row["status"] != 200 for row in queries),
                    "unsent": sum(row["lane"] == "query" and not row["sent"] for row in records)}
    source_at_end = git_identity()
    report = {"schema": "agentfabric.open-loop/1", "source": source_at_start,
              "clock_anchor": {"monotonic_ns": clock_anchor_monotonic_ns, "unix_ns": clock_anchor_unix_ns},
              "source_at_end": source_at_end,
              "source_changed_during_run": source_at_end != source_at_start,
              "dataset_sha256": sha256(args.corpus), "dataset": str(args.corpus),
              "query_dataset_sha256": sha256(args.query_corpus) if getattr(args, "query_corpus", None) else None,
              "query_dataset": str(args.query_corpus) if getattr(args, "query_corpus", None) else None,
              "seed": args.seed, "url": args.url, "ingest_path": args.ingest_path,
              "environment": environment,
              "missing_environment_fields": missing_environment,
              "qualification": ("SOURCE_CHANGED" if source_at_end != source_at_start else
                                "PROVISIONAL" if not missing_environment else "INCOMPLETE_METADATA"),
              "host": {"platform": platform.platform(), "cpu_logical": psutil.cpu_count(),
                       "cpu_physical": psutil.cpu_count(logical=False),
                       "ram_bytes": psutil.virtual_memory().total,
                       "storage": str(args.out.stat().st_dev),
                       "storage_free_bytes": psutil.disk_usage(str(args.out)).free},
              "driver_resources": {"rss_before_bytes": driver_rss_before,
                  "rss_peak_bytes": driver_peak_rss[0],
                  "rss_after_bytes": driver_process.memory_info().rss,
                  "cpu_seconds": round((driver_cpu_after.user + driver_cpu_after.system) -
                                       (driver_cpu_before.user + driver_cpu_before.system), 3)},
              "config": {"lane": lane, "rate": args.rate, "senders": args.senders, "queue": args.queue,
                         "query_rate": args.query_rate, "query_senders": args.query_senders,
                         "timeout_s": args.timeout, "max_tail_s": getattr(args, "max_tail_s", 30),
                         "count": args.count},
              "elapsed_s": round(elapsed, 3), "counts": counts, "query_counts": query_counts,
              "planned_count": args.count, "stop_reason": stop_reason[0] if stop_reason else None,
              "ingest_request": summary([x["request_ms"] for x in ingest]),
              "ingest_schedule_delay": summary([x["schedule_delay_ms"] for x in ingest]),
              "query_request": summary([x["request_ms"] for x in queries]),
              "query_schedule_delay": summary([x["schedule_delay_ms"] for x in queries]),
              "raw_sha256": sha256(raw_path)}
    (args.out / "summary.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({"counts": counts, "ingest_request": report["ingest_request"],
                      "ingest_schedule_delay": report["ingest_schedule_delay"]}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True, help="authorized local disposable API")
    parser.add_argument("--ingest-token-env", default="AF_BENCH_INGEST_TOKEN")
    parser.add_argument("--query-token-env", default="AF_BENCH_QUERY_TOKEN")
    parser.add_argument("--environment", type=Path, help="JSON with DB, durability, workers, pools, limits, competing workloads")
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--query-corpus", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--rate", type=float, default=20)
    parser.add_argument("--senders", type=int, default=8)
    parser.add_argument("--queue", type=int, default=1000)
    parser.add_argument("--timeout", type=float, default=5)
    parser.add_argument("--max-tail-s", type=float, default=30)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--query-rate", type=float, default=0)
    parser.add_argument("--query-senders", type=int, default=4)
    parser.add_argument("--lane", choices=("ingest", "query", "mixed"), default="ingest")
    parser.add_argument("--ingest-path", default="/v1/otlp/v1/traces")
    parser.add_argument("--stop-file", type=Path, help="stop scheduling when the bounded resource sampler trips")
    parser.add_argument("--query-path", default="/v1/telemetry/traces/{trace_id}")
    args = parser.parse_args()
    args.ingest_token = os.environ[args.ingest_token_env]
    args.query_token = os.environ.get(args.query_token_env, "")
    run(args)
