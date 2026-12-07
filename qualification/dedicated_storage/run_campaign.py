"""Run bounded, revision-pinned AgentFabric PostgreSQL comparisons on a dedicated host.

This deliberately uses the repository's validated open-loop driver and verifier.
It never drops a database or removes evidence. Use --plan for a read-only check.
"""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
import psutil
import psycopg
from psycopg import sql


BASELINE = "966d5982eee3f54533d857e4d5edd5a2f9e9579f"
CANDIDATE = "e8831edd23461fb40d3a862d8e7bf0c65c2042ba"
CORPUS_SHA256 = "224a9b919149761b042ceaf76a1536beed269edb6f9922bd0671831758f70f33"
COUNT_SHORT = 1000
COUNT_SUSTAINED = 100000
RATE = 40
SENDERS = 8
QUEUE = 200
TIMEOUT = 5
SPANS_SHORT = 4474


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")


def revision(root):
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=root))
    return head, dirty


def resources(storage):
    return {"free_disk_bytes": shutil.disk_usage(storage).free,
            "available_memory_bytes": psutil.virtual_memory().available,
            "swap_used_bytes": psutil.swap_memory().used,
            "unix_ns": time.time_ns()}


def host_fingerprint():
    marker = Path("/etc/machine-id")
    if marker.exists():
        return hashlib.sha256(marker.read_bytes().strip()).hexdigest()
    return hashlib.sha256(socket.gethostname().encode()).hexdigest()


def hardware(storage):
    mounts = sorted(psutil.disk_partitions(all=False), key=lambda item: len(item.mountpoint), reverse=True)
    mount = next((item for item in mounts if Path(item.mountpoint) == storage or
                  Path(item.mountpoint) in storage.parents), None)
    disk = shutil.disk_usage(storage)
    model = platform.processor()
    if not model and Path("/proc/cpuinfo").exists():
        model = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                      if line.startswith("model name")), "unknown")
    return {"cpu_count_logical": psutil.cpu_count(), "cpu_model": model,
            "memory_total_bytes": psutil.virtual_memory().total, "storage_total_bytes": disk.total,
            "storage_device": mount.device if mount else None,
            "storage_filesystem": mount.fstype if mount else None,
            "storage_mountpoint": mount.mountpoint if mount else None}


def guard(snapshot, min_free_gib, min_memory_gib):
    return (snapshot["free_disk_bytes"] >= min_free_gib * 2**30 and
            snapshot["available_memory_bytes"] >= min_memory_gib * 2**30)


def choose_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def replace_db(dsn, name):
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, "/" + name, parts.query, parts.fragment))


def db_stats(dsn):
    with psycopg.connect(dsn, autocommit=True) as conn:
        return {"database_bytes": int(conn.execute("SELECT pg_database_size(current_database())").fetchone()[0]),
                "wal_bytes": int(conn.execute("SELECT wal_bytes FROM pg_stat_wal").fetchone()[0])}


def db_settings(dsn):
    keys = ("server_version", "data_directory", "fsync", "synchronous_commit", "full_page_writes", "max_connections",
            "shared_buffers", "max_wal_size", "checkpoint_timeout")
    with psycopg.connect(dsn, autocommit=True) as conn:
        return {key: conn.execute("SHOW " + key).fetchone()[0] for key in keys}


def create_db(admin_dsn, name):
    if not re.fullmatch(r"afq_[a-z0-9_]{1,45}", name):
        raise ValueError("unsafe database name")
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        if conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).fetchone():
            raise FileExistsError("refusing to reuse database " + name)
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))


def wait_ready(process, api_url):
    for _ in range(120):
        if process.poll() is not None:
            raise RuntimeError("task-owned API exited before readiness")
        try:
            with httpx.Client(base_url=api_url, timeout=1) as client:
                if client.get("/v1/ready").status_code == 200:
                    return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise TimeoutError("task-owned API readiness timeout")


def run_one(args, admin_dsn, run_id, variant, index):
    root = args.baseline_root if variant == "baseline" else args.candidate_root
    count = COUNT_SHORT if args.phase == "short" else COUNT_SUSTAINED
    max_seconds = 180 if args.phase == "short" else 3600
    db_name = f"afq_{run_id}_{args.phase[0]}_{index}_{variant[0]}"
    dest = args.out / f"{args.phase}_{index}_{variant}"
    dest.mkdir(mode=0o700)
    create_db(admin_dsn, db_name)
    dsn = replace_db(admin_dsn, db_name)
    data = dest / "private_api_data"
    data.mkdir(mode=0o700)
    env = os.environ.copy()
    env.update(AGENTFABRIC_DATABASE_URL=dsn, AGENTFABRIC_DATA_DIR=str(data),
               AGENTFABRIC_DB_POOL_SIZE="20",
               AGENTFABRIC_RATE_LIMITS="read=100000,ingest=100000,workspace=100000",
               AGENTFABRIC_RATE_LIMIT_MODE="process")
    # Both revisions run without API timing hooks: the accepted baseline lacks them.
    env.pop("AGENTFABRIC_DIAGNOSTIC_LOG", None)
    port = choose_port()
    api_url = f"http://127.0.0.1:{port}"
    api_log = (dest / "private_api.log").open("x")
    process = subprocess.Popen([args.python, "-m", "agentfabric.studio", "serve", "--host", "127.0.0.1",
                                "--port", str(port), "--data-dir", str(data)], cwd=root, env=env,
                               stdout=api_log, stderr=subprocess.STDOUT)
    try:
        wait_ready(process, api_url)
        keyfile = dest / "private_operator.env"
        with (dest / "private_bootstrap.log").open("x") as log:
            result = subprocess.run([args.python, "-m", "agentfabric.studio", "bootstrap", "--workspace",
                                     db_name, "--env-file", str(keyfile), "--data-dir", str(data)],
                                    cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=30)
        if result.returncode:
            raise RuntimeError("bootstrap failed; inspect private log")
        keyfile.chmod(0o600)
        operator = dict(line.split("=", 1) for line in keyfile.read_text().splitlines())["AGENTFABRIC_OPERATOR_KEY"]
        with httpx.Client(base_url=api_url, timeout=10) as client:
            response = client.post("/v1/connections", json={"kind": "python_sdk", "name": db_name},
                                   headers={"Authorization": "Bearer " + operator})
            response.raise_for_status()
            ingest = response.json()["ingest_token"]
        settings = db_settings(dsn)
        if any(settings[k] != "on" for k in ("fsync", "synchronous_commit", "full_page_writes")):
            raise RuntimeError("PostgreSQL durability settings are not all on")
        write_json(dest / "environment.json", {"variant": variant, "trial": index, "phase": args.phase,
                   "source_commit": revision(root)[0], "source_dirty": False, "dataset_sha256": CORPUS_SHA256,
                   "db_version": settings["server_version"], "db_settings": settings,
                   "storage_path": str(args.storage_path), "api_workers": 1, "connection_pool": 20,
                   "offered_rate": RATE, "senders": SENDERS, "queue": QUEUE, "request_timeout_s": TIMEOUT,
                   "api_timing_log": False, "competing_workloads": "dedicated host; measure idle I/O separately"})
        before = db_stats(dsn)
        start = resources(args.storage_path)
        if not guard(start, args.min_free_gib, args.min_memory_gib):
            raise RuntimeError("resource preflight failed")
        benv = os.environ.copy()
        benv.update(AF_BENCH_INGEST_TOKEN=ingest, AF_BENCH_QUERY_TOKEN=operator)
        stop = dest / "resource_stop.json"
        work = dest / "workload"
        with (dest / "driver.log").open("x") as driver_log:
            driver = subprocess.Popen([args.python, "-m", "benchmarks.open_loop", "--url", api_url,
                        "--corpus", str(args.corpus), "--out", str(work), "--environment",
                        str(dest / "environment.json"), "--lane", "ingest", "--count", str(count),
                        "--rate", str(RATE), "--senders", str(SENDERS), "--queue", str(QUEUE),
                        "--timeout", str(TIMEOUT), "--max-tail-s", "30", "--stop-file", str(stop)],
                        cwd=args.candidate_root, env=benv, stdout=driver_log, stderr=subprocess.STDOUT)
            senv = os.environ.copy()
            senv["AF_DIAGNOSTIC_DATABASE_URL"] = dsn
            with (dest / "sampler.log").open("x") as sampler_log, \
                    (dest / "transaction_sampler.log").open("x") as transaction_log:
                sampler = subprocess.Popen([args.python, "-m", "benchmarks.sample_diagnostic", "--out",
                            str(dest / "resource_samples.jsonl"), "--stop-file", str(stop), "--storage-path",
                            str(args.storage_path), "--duration-s", str(max_seconds), "--interval-s", "0.5",
                            "--min-free-disk-gib", str(args.min_free_gib), "--min-memory-gib",
                            str(args.min_memory_gib), "--disposable", "--api-pid", str(process.pid),
                            "--driver-pid", str(driver.pid)], cwd=args.candidate_root, env=senv, stdout=sampler_log,
                            stderr=subprocess.STDOUT)
                transaction_sampler = subprocess.Popen([args.python, str(Path(__file__).with_name("sample_transactions.py")),
                            "--out", str(dest / "transaction_samples.jsonl"), "--duration-s", str(max_seconds),
                            "--interval-s", "0.5", "--storage-path", str(args.storage_path)],
                            cwd=args.candidate_root, env=senv, stdout=transaction_log,
                            stderr=subprocess.STDOUT)
                deadline = time.monotonic() + max_seconds
                while driver.poll() is None:
                    time.sleep(1)
                    snapshot = resources(args.storage_path)
                    if (not guard(snapshot, args.min_free_gib, args.min_memory_gib) or
                            time.monotonic() > deadline or sampler.poll() not in (None, 0) or
                            transaction_sampler.poll() not in (None, 0)):
                        if not stop.exists():
                            write_json(stop, {"reason": "resource_or_deadline", "unix_ns": time.time_ns()})
                        driver.terminate()
                        driver.wait(timeout=10)
                        break
                if sampler.poll() is None:
                    sampler.terminate()
                    sampler.wait(timeout=10)
                if transaction_sampler.poll() is None:
                    transaction_sampler.terminate()
                    transaction_sampler.wait(timeout=10)
                if (not (dest / "resource_samples.jsonl").exists() or
                        not (dest / "transaction_samples.jsonl").exists() or
                        (dest / "resource_samples.jsonl").stat().st_size == 0 or
                        (dest / "transaction_samples.jsonl").stat().st_size == 0):
                    raise RuntimeError("required PostgreSQL/host sampler evidence missing")
        after = db_stats(dsn)
        end = resources(args.storage_path)
        write_json(dest / "resource.json", {"before": before, "after": after, "start": start,
                                            "end": end, "driver_exit": driver.returncode})
        if driver.returncode or not (work / "summary.json").exists():
            raise RuntimeError("driver failed or stopped; preserve raw offer evidence")
        with (dest / "verification.log").open("x") as verify_log:
            verified = subprocess.run([args.python, "-m", "benchmarks.verify_open_loop", "--run",
                    str(work), "--corpus", str(args.corpus), "--url", api_url, "--timeout", "5"],
                    cwd=args.candidate_root, env=benv, stdout=verify_log, stderr=subprocess.STDOUT,
                    timeout=3600 if args.phase == "sustained" else 120)
        if verified.returncode:
            raise RuntimeError("post-run exhaustive verification failed")
        summary = json.loads((work / "summary.json").read_text())
        verification = json.loads((work / "verification.json").read_text())
        counts = summary["counts"]
        accounting = (counts["scheduled"] == counts["sent"] == count and
                      counts["unsent"] == counts["timed_out"] == counts["rejected"] == 0 and
                      counts["accepted"] == counts["offered_spans"] == verification["acknowledged_verified_spans"] and
                      verification["missing_spans"] == verification["mismatches"] == 0)
        latency = summary["ingest_request"]
        latency_ok = (latency["p95_ms"] <= 50 and latency["p99_ms"] <= 150 and
                      latency["p99_9_ms"] <= 500)
        # Arrival backlog requires review of the raw schedule curve, not a newly invented numerical threshold.
        result = {"variant": variant, "phase": args.phase, "trial": index, "accounting_pass": accounting,
                  "latency_pass": latency_ok, "counts": counts, "request_latency": latency,
                  "arrival_delay": summary["ingest_schedule_delay"],
                  "verified_spans": verification["acknowledged_verified_spans"],
                  "db_delta_bytes": after["database_bytes"] - before["database_bytes"],
                  "wal_delta_bytes": after["wal_bytes"] - before["wal_bytes"]}
        write_json(dest / "result.json", result)
        print(json.dumps({"trial": index, "variant": variant, "phase": args.phase,
                          "accounting_pass": accounting, "latency_pass": latency_ok,
                          "p95_ms": latency["p95_ms"], "p99_ms": latency["p99_ms"],
                          "p99_9_ms": latency["p99_9_ms"]}), flush=True)
        return result
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        api_log.close()


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("plan", "short", "sustained"))
    parser.add_argument("--baseline-root", type=Path)
    parser.add_argument("--candidate-root", type=Path)
    parser.add_argument("--corpus", type=Path)
    parser.add_argument("--admin-url-file", type=Path, help="private PostgreSQL CREATE DATABASE URL file")
    parser.add_argument("--out", type=Path, help="new private evidence directory on durable storage")
    parser.add_argument("--storage-path", type=Path, help="mount containing PostgreSQL data and WAL")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--min-free-gib", type=int, default=40)
    parser.add_argument("--min-memory-gib", type=int, default=8)
    parser.add_argument("--short-evidence", type=Path, help="successful short phase output; required for sustained")
    parser.add_argument("--execute", action="store_true", help="actually create task-owned databases and run load")
    parser.add_argument("--exclusive", action="store_true", help="operator attests host is dedicated for this campaign")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.phase == "plan":
        print(json.dumps({"baseline": BASELINE, "candidate": CANDIDATE, "corpus_sha256": CORPUS_SHA256,
                          "short": {"trials_per_variant": 3, "offers": COUNT_SHORT, "rate": RATE},
                          "sustained": {"trials_per_variant": 3, "offers": COUNT_SUSTAINED, "rate": RATE},
                          "senders": SENDERS, "queue": QUEUE, "timeout_s": TIMEOUT,
                          "min_free_gib": args.min_free_gib, "min_memory_gib": args.min_memory_gib}, indent=2))
        return 0
    if not args.execute or not args.exclusive:
        raise SystemExit("refusing load: --execute and --exclusive are both required")
    required = (args.baseline_root, args.candidate_root, args.corpus, args.admin_url_file, args.out,
                args.storage_path)
    if any(value is None for value in required):
        raise SystemExit("missing required path; see --help")
    args.baseline_root = args.baseline_root.resolve(strict=True)
    args.candidate_root = args.candidate_root.resolve(strict=True)
    args.corpus = args.corpus.resolve(strict=True)
    args.storage_path = args.storage_path.resolve(strict=True)
    args.admin_url_file = args.admin_url_file.resolve(strict=True)
    args.out = args.out.resolve()
    if args.out.exists():
        raise FileExistsError("evidence directory already exists")
    if args.out.parent.stat().st_dev != args.storage_path.stat().st_dev:
        raise ValueError("output and PostgreSQL storage must be on the same declared durable filesystem")
    if hardware(args.storage_path)["storage_filesystem"] not in ("ext4", "xfs"):
        raise ValueError("declared storage must be a mounted ext4 or XFS filesystem")
    if args.min_free_gib < 40 or args.min_memory_gib < 8:
        raise ValueError("cannot lower safety guards")
    if digest(args.corpus) != CORPUS_SHA256:
        raise ValueError("corpus hash mismatch")
    for root, expected in ((args.baseline_root, BASELINE), (args.candidate_root, CANDIDATE)):
        head, dirty = revision(root)
        if head != expected or dirty:
            raise ValueError(f"checkout must be clean at {expected}")
    if args.phase == "sustained":
        if args.short_evidence is None:
            raise ValueError("--short-evidence is required before sustained phase")
        short = args.short_evidence.resolve(strict=True)
        manifest = json.loads((short / "phase_result.json").read_text())
        previous = json.loads((short / "campaign.json").read_text())
        if (manifest.get("phase") != "short" or not manifest.get("candidate_three_pass") or
                previous.get("baseline") != BASELINE or previous.get("candidate") != CANDIDATE or
                previous.get("corpus_sha256") != CORPUS_SHA256 or previous.get("rate") != RATE or
                previous.get("senders") != SENDERS or previous.get("queue") != QUEUE or
                previous.get("timeout_s") != TIMEOUT or
                previous.get("host_fingerprint") != host_fingerprint() or
                previous.get("storage_path") != str(args.storage_path)):
            raise ValueError("three passing candidate short trials are required")
        review = json.loads((short / "arrival_review.json").read_text())
        if review.get("no_sustained_arrival_backlog") is not True or not review.get("reviewer"):
            raise ValueError("review short-trial raw arrival curves before sustained phase")
    start = resources(args.storage_path)
    if not guard(start, args.min_free_gib, args.min_memory_gib):
        raise RuntimeError("insufficient disk or memory for dedicated campaign")
    admin_dsn = args.admin_url_file.read_text().strip()
    settings = db_settings(admin_dsn)
    if not settings["server_version"].startswith("16."):
        raise RuntimeError("the supplied PostgreSQL/diagnostic sampler contract requires PostgreSQL 16")
    if any(settings[k] != "on" for k in ("fsync", "synchronous_commit", "full_page_writes")):
        raise RuntimeError("PostgreSQL durability settings are not all on")
    if args.phase == "sustained" and previous.get("db_settings") != settings:
        raise ValueError("PostgreSQL settings changed since the passing short phase")
    run_id = os.urandom(4).hex()
    args.out.mkdir(mode=0o700)
    write_json(args.out / "campaign.json", {"phase": args.phase, "run_id": run_id,
                "baseline": BASELINE, "candidate": CANDIDATE, "corpus_sha256": CORPUS_SHA256,
                "host_fingerprint": host_fingerprint(), "storage_path": str(args.storage_path),
                "hardware": hardware(args.storage_path),
                "db_settings": settings, "start_resources": start, "min_free_gib": args.min_free_gib,
                "min_memory_gib": args.min_memory_gib, "count": COUNT_SHORT if args.phase == "short" else COUNT_SUSTAINED,
                "rate": RATE, "senders": SENDERS, "queue": QUEUE, "timeout_s": TIMEOUT})
    results = []
    try:
        for index in (1, 2, 3):
            for variant in ("baseline", "candidate") if index % 2 else ("candidate", "baseline"):
                result = run_one(args, admin_dsn, run_id, variant, index)
                results.append(result)
                if variant == "candidate" and not (result["accounting_pass"] and result["latency_pass"]):
                    raise RuntimeError("candidate trial failed; stop progression and preserve evidence")
        write_json(args.out / "phase_result.json", {"phase": args.phase, "results": results,
                   "candidate_three_pass": all(x["accounting_pass"] and x["latency_pass"]
                                               for x in results if x["variant"] == "candidate"),
                   "arrival_backlog_review_required": True})
    except BaseException as exc:
        write_json(args.out / "failure.json", {"type": type(exc).__name__, "message": str(exc),
                                              "unix_ns": time.time_ns(), "completed_results": results})
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
