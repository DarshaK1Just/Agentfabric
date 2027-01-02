"""One bounded ingest trial on an explicitly disposable local PostgreSQL database.

Requires a dedicated database URL in an environment variable. Creates and drops
only a task-owned schema; never touches other databases or containers.
"""

import argparse
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from argparse import Namespace
from pathlib import Path

import httpx
import psutil
import psycopg

from agentfabric.studio.auth import create_key, create_workspace
from agentfabric.studio.config import Settings
from agentfabric.studio.db import open_db
from benchmarks.open_loop import documents, run, sha256
from benchmarks.verify_open_loop import verify


def scoped_url(url, schema):
    return url + ("&" if "?" in url else "?") + "options=-csearch_path%3D" + schema


def choose_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def settings_snapshot(admin):
    keys = ("server_version", "fsync", "synchronous_commit", "full_page_writes",
            "wal_level", "max_connections", "shared_buffers", "work_mem",
            "max_wal_size", "checkpoint_timeout")
    return {key: admin.execute(f"SHOW {key}").fetchone()[0] for key in keys}


def wait_healthy(url, process):
    with httpx.Client(base_url=url, timeout=1) as client:
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError("API exited before ready")
            try:
                if client.get("/v1/health").status_code == 200:
                    return
            except httpx.RequestError:
                pass
            time.sleep(.1)
    raise RuntimeError("API did not become healthy")


def sample_waits(db_url, app_name, out, done, errors):
    try:
        with psycopg.connect(db_url, autocommit=True, application_name="af_m2_sampler") as conn, out.open("w") as sink:
            while not done.wait(.05):
                rows = conn.execute("SELECT wait_event_type,wait_event,state,COUNT(*) "
                    "FROM pg_stat_activity WHERE application_name=%s "
                    "GROUP BY wait_event_type,wait_event,state", (app_name,)).fetchall()
                sink.write(json.dumps({"monotonic_ns": time.monotonic_ns(),
                    "activity": [{"wait_type": row[0], "wait_event": row[1],
                                  "state": row[2], "connections": row[3]} for row in rows]}) + "\n")
    except Exception as exc:
        errors.append(exc)


def run_trial(args):
    if args.out.exists():
        raise FileExistsError(args.out)
    if not args.disposable:
        raise ValueError("pass --disposable for a task-owned local PostgreSQL instance")
    if not args.exclusive_confirmed:
        raise ValueError("pass --exclusive-confirmed only after Claude has released the measurement window")
    if args.storage_kind not in ("physical", "tmpfs"):
        raise ValueError("declare physical or tmpfs PostgreSQL storage")
    storage_parent = args.out.parent
    while not storage_parent.exists():
        storage_parent = storage_parent.parent
    if psutil.disk_usage(str(storage_parent)).free < 12 * 1024**3:
        raise RuntimeError("less than 12 GiB free at output storage")
    if psutil.virtual_memory().available < 8 * 1024**3:
        raise RuntimeError("less than 8 GiB available RAM")
    competitors = []
    for process in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            command = process.info["cmdline"] or []
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if process.pid != os.getpid() and any(token in command for token in ("unittest", "pytest")):
            competitors.append({"pid": process.pid, "name": process.info["name"]})
    if competitors:
        raise RuntimeError(f"concurrent test processes detected: {competitors}")
    db_url = os.environ[args.database_url_env]
    args.out.mkdir(parents=True)
    schema = "af_m2_" + uuid.uuid4().hex[:16]
    with psycopg.connect(db_url, autocommit=True) as admin:
        db_settings = settings_snapshot(admin)
        if db_settings["fsync"] != "on" or db_settings["synchronous_commit"] == "off":
            raise ValueError("durability settings do not qualify for this runner")
        wal_before = int(admin.execute("SELECT wal_bytes FROM pg_stat_wal").fetchone()[0])
        admin.execute(f"CREATE SCHEMA {schema}")
    scoped = scoped_url(db_url, schema)
    api = None
    try:
        with tempfile.TemporaryDirectory(prefix="af-m2-trial-") as directory:
            settings = Settings(data_dir=Path(directory), runner="disabled", database_url=scoped)
            conn = open_db(settings)
            workspace = create_workspace(conn, "m2-disposable")
            _, operator = create_key(conn, workspace, "operator", "m2-local")
            _, reader = create_key(conn, workspace, "viewer", "m2-reader")
            conn.close()
            port = choose_port()
            url = f"http://127.0.0.1:{port}"
            app_name = "af_m2_api_" + schema
            env = dict(os.environ, AGENTFABRIC_DATABASE_URL=scoped,
                       PYTHONPATH=str(Path(__file__).resolve().parents[1]), PGAPPNAME=app_name)
            if args.rate_limits:
                env["AGENTFABRIC_RATE_LIMITS"] = args.rate_limits
            with (args.out / "api.log").open("w") as log:
                api = subprocess.Popen([os.sys.executable, "-m", "agentfabric.studio", "serve",
                    "--port", str(port), "--data-dir", directory], env=env,
                    stdout=log, stderr=subprocess.STDOUT)
                try:
                    wait_healthy(url, api)
                    with httpx.Client(base_url=url, timeout=5) as client:
                        response = client.post("/v1/connections", json={"kind": "python_sdk", "name": "m2-native"},
                            headers={"Authorization": f"Bearer {operator}"})
                        response.raise_for_status()
                        ingest_token = response.json()["ingest_token"]
                        if args.lane in ("query", "mixed"):
                            query_corpus = args.query_corpus or args.corpus
                            if args.lane == "mixed" and args.query_corpus is None:
                                raise ValueError("mixed lane requires separate --query-corpus")
                            accepted = 0
                            for doc in documents(query_corpus, args.count):
                                response = client.post("/v1/otlp/v1/traces", json=doc,
                                    headers={"Authorization": f"Bearer {ingest_token}"})
                                response.raise_for_status()
                                accepted += int(response.headers.get("X-AgentFabric-Accepted-Spans", 0))
                            (args.out / "query_preload.json").write_text(json.dumps({
                                "accepted_spans": accepted, "corpus_sha256": sha256(query_corpus)}) + "\n")
                    workload = args.out / "workload"
                    environment = {
                        "db_version": db_settings["server_version"], "db_settings": db_settings,
                        "durability": {"fsync": db_settings["fsync"],
                                       "synchronous_commit": db_settings["synchronous_commit"]},
                        "storage_kind": args.storage_kind, "api_workers": 1, "workers": 0,
                        "connection_pools": {"postgres_per_process_size": int(env.get("AGENTFABRIC_DB_POOL_SIZE", "20")),
                                             "acquire_timeout_s": 10},
                        "rate_limits": args.rate_limits or "AgentFabric defaults: read=600/min, ingest=6000/min",
                        "warmup_s": 0,
                        "measurement_s": args.count / (args.query_rate if args.lane == "query" else args.rate),
                        "competing_workloads": args.competing_workloads,
                    }
                    env_file = args.out / "environment.json"
                    env_file.write_text(json.dumps(environment, indent=2) + "\n")
                    done = threading.Event()
                    sampler_errors = []
                    sampler = threading.Thread(target=sample_waits,
                        args=(db_url, app_name, args.out / "pg_wait_samples.jsonl", done, sampler_errors),
                        daemon=True) if args.profile else None
                    if sampler:
                        sampler.start()
                    try:
                        run(Namespace(url=url, ingest_token=ingest_token, query_token=reader,
                            corpus=args.corpus, out=workload, count=args.count, rate=args.rate,
                            query_corpus=args.query_corpus,
                            senders=args.senders, queue=args.queue, timeout=args.timeout,
                            max_tail_s=args.max_tail_s,
                            seed=args.seed, query_rate=args.query_rate, query_senders=args.query_senders,
                            lane=args.lane, ingest_path="/v1/otlp/v1/traces",
                            query_path="/v1/telemetry/traces/{trace_id}", environment=env_file))
                    finally:
                        done.set()
                        if sampler:
                            sampler.join(timeout=5)
                    if sampler_errors:
                        raise sampler_errors[0]
                    if args.lane != "query":
                        verify(Namespace(run=workload, corpus=args.corpus, url=url,
                            query_token=reader, timeout=args.timeout,
                            query_path="/v1/telemetry/traces/{trace_id}"))
                    with psycopg.connect(scoped, autocommit=True) as stats:
                        schema_bytes = int(stats.execute("SELECT COALESCE(SUM(pg_total_relation_size(c.oid)),0) "
                            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                            "WHERE n.nspname=current_schema()").fetchone()[0])
                        stored_spans = int(stats.execute("SELECT COUNT(*) FROM telemetry_spans").fetchone()[0])
                        wal_after = int(stats.execute("SELECT wal_bytes FROM pg_stat_wal").fetchone()[0])
                    process = psutil.Process(api.pid)
                    resource = {"schema_bytes": schema_bytes, "stored_spans": stored_spans,
                                "wal_bytes_delta_host": wal_after - wal_before,
                                "api_cpu_seconds": sum(process.cpu_times()[:2]),
                                "api_rss_bytes": process.memory_info().rss,
                                "storage_kind": args.storage_kind,
                                "corpus_sha256": sha256(args.corpus)}
                    (args.out / "resource.json").write_text(json.dumps(resource, indent=2) + "\n")
                finally:
                    if api is not None:
                        api.terminate()
                        try:
                            api.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            api.kill()
                            api.wait()
    finally:
        with psycopg.connect(db_url, autocommit=True) as admin:
            admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--disposable", action="store_true")
    parser.add_argument("--exclusive-confirmed", action="store_true")
    parser.add_argument("--database-url-env", default="AF_M2_DATABASE_URL")
    parser.add_argument("--storage-kind", choices=("physical", "tmpfs"), required=True)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--query-corpus", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--rate", type=float, required=True)
    parser.add_argument("--senders", type=int, default=8)
    parser.add_argument("--queue", type=int, default=1000)
    parser.add_argument("--timeout", type=float, default=5)
    parser.add_argument("--max-tail-s", type=float, default=30)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--lane", choices=("ingest", "query", "mixed"), default="ingest")
    parser.add_argument("--query-rate", type=float, default=0)
    parser.add_argument("--query-senders", type=int, default=4)
    parser.add_argument("--competing-workloads", default="none observed at trial start")
    parser.add_argument("--rate-limits", default="", help="explicit disposable-instance limit configuration; recorded in results")
    parser.add_argument("--profile", action="store_true", help="sample PostgreSQL API wait events; use in separate profiling trials")
    run_trial(parser.parse_args())
