"""Bounded native OTLP readback campaign. Never opens the expected-outcome oracle."""

import argparse
import gzip
import json
import os
import socket
import statistics
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import httpx
import psutil
from fastapi.testclient import TestClient

from agentfabric.studio.api import create_app
from agentfabric.studio.auth import create_key, create_workspace
from agentfabric.studio.config import Settings
from agentfabric.studio.db import open_db


def source_spans(doc):
    out = {}
    for rs in doc["resourceSpans"]:
        attrs = {x["key"]: next(iter(x["value"].values())) for x in rs["resource"]["attributes"]}
        for ss in rs["scopeSpans"]:
            for s in ss["spans"]:
                out[s["spanId"].lower()] = {
                    "trace_id": s["traceId"].lower(), "span_id": s["spanId"].lower(),
                    "parent_span_id": s.get("parentSpanId", "").lower() or None,
                    "name": s["name"], "service_name": attrs.get("service.name", "unknown-service"),
                    "service_version": attrs.get("service.version"),
                    "start_ns": str(s["startTimeUnixNano"]),
                    "end_ns": str(s.get("endTimeUnixNano") or s["startTimeUnixNano"]),
                    "scope_name": (ss.get("scope") or {}).get("name", "")}
    return out


def percentile(items, fraction):
    if not items:
        return None
    ordered = sorted(items)
    return round(ordered[min(len(ordered) - 1, int((len(ordered) - 1) * fraction))], 3)


@contextmanager
def client_for(settings, transport, timeout, stats):
    if transport == "testclient":
        with TestClient(create_app(settings), raise_server_exceptions=False) as client:
            yield client
        return
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, AGENTFABRIC_DATABASE_URL=settings.database_url,
               PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    process = subprocess.Popen([os.sys.executable, "-m", "agentfabric.studio", "serve", "--port", str(port),
                                "--data-dir", str(settings.data_dir)], env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    observed = psutil.Process(process.pid)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=timeout) as client:
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError("API server exited during startup")
                try:
                    if client.get("/v1/health").status_code == 200:
                        break
                except (httpx.ConnectError, httpx.ReadTimeout):
                    pass
                time.sleep(.1)
            else:
                raise RuntimeError("API server did not become healthy")
            before = observed.cpu_times()
            yield client
            after = observed.cpu_times()
            stats["api_cpu_seconds"] = round((after.user + after.system) - (before.user + before.system), 3)
            stats["api_final_rss_bytes"] = observed.memory_info().rss
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def run(args):
    if not (1 <= args.count <= 10000 and 0 < args.rate <= 100 and 0 < args.duration <= 180
            and 1 <= args.tenants <= 10 and 1 <= args.reader_keys <= 4 and 0 < args.timeout <= 30):
        raise SystemExit("bounded count/rate/duration required")
    with gzip.open(args.corpus, "rt") as stream:
        docs = [json.loads(next(stream)) for _ in range(args.count)]
    if args.mode == "single-resource-control":
        for doc in docs:
            doc["resourceSpans"] = doc["resourceSpans"][:1]
    requests, readbacks = [], []
    schema, database_url = None, args.database_url
    if database_url:
        import psycopg
        schema = "af_native_" + uuid.uuid4().hex[:12]
        with psycopg.connect(database_url, autocommit=True) as admin:
            admin.execute(f"CREATE SCHEMA {schema}")
        database_url += ("&" if "?" in database_url else "?") + "options=-csearch_path%3D" + schema
    try:
        try:
            _run(args, docs, requests, readbacks, database_url)
        except Exception as exc:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps({"campaign_error": type(exc).__name__,
                                            "scheduled_requests": len(docs), "offered_requests": len(requests),
                                            "unserved_requests": len(docs) - len(requests),
                                            "requests": requests, "readbacks": readbacks}, indent=2) + "\n")
            raise
    finally:
        if schema:
            with psycopg.connect(args.database_url, autocommit=True) as admin:
                admin.execute(f"DROP SCHEMA {schema} CASCADE")


def _run(args, docs, requests, readbacks, database_url):
    with tempfile.TemporaryDirectory(prefix="af-native-otlp-") as directory:
        settings = Settings(data_dir=Path(directory), runner="disabled", database_url=database_url)
        conn = open_db(settings)
        tenants = []
        for tenant_index in range(args.tenants):
            workspace = create_workspace(conn, f"native-acceptance-{tenant_index}")
            _, operator = create_key(conn, workspace, "operator", "local-campaign")
            readers = [create_key(conn, workspace, "viewer", f"readback-{i}")[1] for i in range(args.reader_keys)]
            tenants.append({"workspace": workspace, "operator": operator, "readers": readers})
        stats = {}
        if database_url:
            stats["wal_bytes_before"] = int(conn.execute("SELECT wal_bytes FROM pg_stat_wal").fetchone()[0])
        with client_for(settings, args.transport, args.timeout, stats) as client:
            for tenant in tenants:
                created = client.post("/v1/connections", json={"kind": "python_sdk", "name": "native"},
                                      headers={"Authorization": f"Bearer {tenant['operator']}"})
                if created.status_code != 201:
                    raise RuntimeError("connection setup failed")
                tenant["token"] = created.json()["ingest_token"]
            start = time.monotonic()
            consecutive_transport_errors = 0
            for index, doc in enumerate(docs):
                if time.monotonic() - start > args.duration:
                    break
                scheduled = start + index / args.rate
                remaining = scheduled - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining)
                sent = time.monotonic()
                tenant_index = index % args.tenants
                tenant = tenants[tenant_index]
                expected = source_spans(doc)
                trace_id = next(iter(expected.values()))["trace_id"]
                try:
                    response = client.post("/v1/otlp/v1/traces", content=json.dumps(doc).encode(),
                                           headers={"Authorization": f"Bearer {tenant['token']}", "Content-Type": "application/json"})
                    status = response.status_code
                    accepted = int(response.headers.get("X-AgentFabric-Accepted-Spans", 0))
                    duplicates = int(response.headers.get("X-AgentFabric-Duplicate-Spans", 0))
                    rejected = int(response.headers.get("X-AgentFabric-Rejected-Spans", 0))
                    error = response.text[:300] if status != 200 else None
                    consecutive_transport_errors = 0
                except httpx.RequestError as exc:
                    status, accepted, duplicates, rejected, error = 0, 0, 0, 0, type(exc).__name__
                    consecutive_transport_errors += 1
                ended = time.monotonic()
                requests.append({"index": index, "tenant_index": tenant_index, "trace_id": trace_id, "offered_spans": len(expected),
                                 "status": status, "accepted": accepted, "duplicates": duplicates,
                                 "rejected": rejected, "error": error,
                                 "schedule_delay_ms": round((sent - scheduled) * 1000, 3),
                                 "scheduled_to_response_ms": round((ended - scheduled) * 1000, 3)})
                if consecutive_transport_errors >= 5:
                    break
                read_started = time.monotonic()
                try:
                    detail = client.get(f"/v1/telemetry/traces/{trace_id}",
                                        headers={"Authorization": f"Bearer {tenant['readers'][(index // args.tenants) % len(tenant['readers'])]}"})
                    read_status, view = detail.status_code, detail.json() if detail.status_code == 200 else None
                except (httpx.RequestError, ValueError):
                    read_status, view = 0, None
                read_ms = round((time.monotonic() - read_started) * 1000, 3)
                if read_status != 200:
                    readbacks.append({"trace_id": trace_id, "status": read_status, "verified_spans": 0,
                                      "query_ms": read_ms})
                    continue
                observed = {s["span_id"]: s for s in view["spans"]}
                mismatches = []
                for sid, original in expected.items():
                    stored = observed.get(sid)
                    if stored is None:
                        mismatches.append(sid + ":missing")
                        continue
                    for key in ("trace_id", "span_id", "parent_span_id", "name", "service_name",
                                "service_version", "start_ns", "end_ns"):
                        if stored[key] != original[key]:
                            mismatches.append(sid + ":" + key)
                    if stored["scope"]["name"] != original["scope_name"]:
                        mismatches.append(sid + ":scope")
                unexpected = sorted(set(observed) - set(expected))
                mismatches.extend(sid + ":unexpected" for sid in unexpected)
                readbacks.append({"trace_id": trace_id, "status": 200,
                                  "verified_spans": sum(sid in observed and not any(x.startswith(sid + ":") for x in mismatches)
                                                        for sid in expected),
                                  "query_ms": read_ms,
                                  "stored_spans": len(observed), "integrity_verified": view["integrity_verified"],
                                  "structure": view["structure"], "business_outcome": view["business_outcome"],
                                  "mismatches": mismatches})
            elapsed = time.monotonic() - start
        if database_url:
            stats["wal_bytes_after"] = int(conn.execute("SELECT wal_bytes FROM pg_stat_wal").fetchone()[0])
            stats["schema_bytes"] = int(conn.execute("SELECT COALESCE(SUM(pg_total_relation_size(c.oid)),0) "
                                                     "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                                                     "WHERE n.nspname=current_schema()").fetchone()[0])
        conn.close()
    latency = [x["scheduled_to_response_ms"] for x in requests]
    result = {"schema": "agentfabric.native-otlp-acceptance/1", "backend": args.backend,
              "corpus": str(args.corpus), "mode": args.mode, "engine": "PostgreSQL 16 disposable schema" if database_url else "SQLite disposable",
              "transport": args.transport, "request_timeout_s": args.timeout if args.transport == "network" else None,
              "rate_per_s": args.rate, "tenants": args.tenants, "reader_keys_per_tenant": args.reader_keys,
              "tenant_assignment": "round-robin synthetic test tenants; not source-corpus tenant identities",
              "resource_stats": stats,
              "elapsed_s": round(elapsed, 3), "scheduled_requests": len(docs), "offered_requests": len(requests),
              "unserved_requests": len(docs) - len(requests),
              "offered_spans": sum(x["offered_spans"] for x in requests),
              "accepted_spans": sum(x["accepted"] for x in requests),
              "duplicate_spans": sum(x["duplicates"] for x in requests),
              "rejected_spans": sum(x["rejected"] for x in requests),
              "readback_verified_spans": sum(x["verified_spans"] for x in readbacks if x.get("integrity_verified")),
              "readback_mismatches": sum(len(x.get("mismatches", [])) for x in readbacks),
              "p50_ms": percentile(latency, .5), "p95_ms": percentile(latency, .95),
              "p99_ms": percentile(latency, .99),
              "query_p50_ms": percentile([x["query_ms"] for x in readbacks], .5),
              "query_p95_ms": percentile([x["query_ms"] for x in readbacks], .95),
              "query_p99_ms": percentile([x["query_ms"] for x in readbacks], .99),
              "requests": requests, "readbacks": readbacks}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({k: result[k] for k in ("offered_requests", "offered_spans", "accepted_spans", "rejected_spans",
                                              "readback_verified_spans", "readback_mismatches", "p50_ms", "p95_ms", "p99_ms")}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--rate", type=float, default=20)
    parser.add_argument("--duration", type=float, default=120)
    parser.add_argument("--backend", default="01d4d73ad4f033854ecf346dee699755fbdb8dc9 + research branch")
    parser.add_argument("--database-url", default="", help="disposable PostgreSQL admin URL; creates and drops one private schema")
    parser.add_argument("--transport", choices=("testclient", "network"), default="testclient")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--mode", choices=("raw-native", "single-resource-control"), default="raw-native")
    parser.add_argument("--reader-keys", type=int, default=2)
    parser.add_argument("--tenants", type=int, default=1)
    parser.add_argument("--out", type=Path, required=True)
    run(parser.parse_args())
