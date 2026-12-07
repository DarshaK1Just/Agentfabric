"""Bounded PostgreSQL and host sampler for a disposable AgentFabric campaign.

Read-only database queries. Writes JSONL to a new file and a stop signal to a
new file if resource guardrails trip. The owner of the load process must honor
that stop signal; this sampler never signals unrelated processes or containers.
"""

import argparse
import json
import os
import time
from pathlib import Path

import psutil
import psycopg
from psycopg.rows import dict_row


def _pressure(name):
    path = Path("/proc/pressure") / name
    try:
        return path.read_text().splitlines()[0]
    except OSError:
        return None


def _vmstat():
    wanted = {"pswpin", "pswpout", "pgmajfault"}
    try:
        return {key: int(value) for key, value in
                (line.split() for line in Path("/proc/vmstat").read_text().splitlines()) if key in wanted}
    except OSError:
        return {}


def _process(pid):
    if not pid:
        return None
    try:
        process = psutil.Process(pid)
        cpu = process.cpu_times()
        io = process.io_counters()
        switches = process.num_ctx_switches()
        return {"pid": pid, "cpu_user_s": cpu.user, "cpu_system_s": cpu.system,
                "rss_bytes": process.memory_info().rss, "threads": process.num_threads(),
                "voluntary_switches": switches.voluntary,
                "involuntary_switches": switches.involuntary,
                "read_bytes": io.read_bytes, "write_bytes": io.write_bytes}
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return {"pid": pid, "unavailable": True}


def _database(conn):
    query = lambda sql: [dict(row) for row in conn.execute(sql).fetchall()]
    return {
        "activity": query("SELECT state,wait_event_type,wait_event,count(*) AS connections "
                          "FROM pg_stat_activity WHERE datname=current_database() "
                          "AND application_name <> 'af_diagnostic_sampler' "
                          "GROUP BY state,wait_event_type,wait_event"),
        "advisory_locks": query("SELECT granted,count(*) AS locks FROM pg_locks "
                                "WHERE locktype='advisory' GROUP BY granted"),
        "wal": query("SELECT wal_records,wal_fpi,wal_bytes,wal_buffers_full FROM pg_stat_wal")[0],
        "checkpoints": query("SELECT checkpoints_timed,checkpoints_req,checkpoint_write_time,"
                             "checkpoint_sync_time,buffers_checkpoint FROM pg_stat_bgwriter")[0],
        "database": query("SELECT xact_commit,xact_rollback,blks_read,blks_hit,temp_bytes,"
                          "deadlocks,blk_read_time,blk_write_time FROM pg_stat_database "
                          "WHERE datname=current_database()")[0],
    }


def sample(args):
    if args.out.exists() or args.stop_file.exists():
        raise FileExistsError("diagnostic output and stop file must be new")
    if not args.disposable:
        raise ValueError("pass --disposable only for an authorized task-owned PostgreSQL instance")
    if not args.out.is_absolute() or not args.stop_file.is_absolute():
        raise ValueError("output paths must be absolute")
    dsn = os.environ[args.database_url_env]
    disk = psutil.disk_io_counters(perdisk=True)
    root_device = next((part.device.rsplit("/", 1)[-1] for part in psutil.disk_partitions()
                        if part.mountpoint == "/"), "")
    started = time.monotonic()
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row,
                         application_name="af_diagnostic_sampler") as conn, args.out.open("x") as sink:
        while time.monotonic() - started < args.duration_s:
            tick = time.monotonic()
            vm = psutil.virtual_memory()
            swap = psutil.swap_memory()
            storage = psutil.disk_usage(args.storage_path)
            cpu = psutil.cpu_times()
            disk = psutil.disk_io_counters(perdisk=True)
            device_io = disk.get(root_device)
            row = {"unix_ns": time.time_ns(), "monotonic_ns": time.monotonic_ns(),
                   "host": {"available_memory_bytes": vm.available,
                            "swap_free_bytes": swap.free, "swap_in_bytes": swap.sin,
                            "swap_out_bytes": swap.sout, "free_disk_bytes": storage.free,
                            "cpu_user_s": cpu.user, "cpu_system_s": cpu.system,
                            "cpu_idle_s": cpu.idle, "cpu_iowait_s": cpu.iowait,
                            "pressure_cpu": _pressure("cpu"), "pressure_memory": _pressure("memory"),
                            "pressure_io": _pressure("io"), "vmstat": _vmstat(),
                            "root_device": root_device,
                            "root_device_io": device_io._asdict() if device_io else None},
                   "processes": {"api": _process(args.api_pid), "driver": _process(args.driver_pid)},
                   "postgres": _database(conn)}
            sink.write(json.dumps(row, default=str, separators=(",", ":")) + "\n")
            sink.flush()
            reason = ("disk_below_guard" if storage.free < args.min_free_disk_gib * 1024**3 else
                      "memory_below_guard" if vm.available < args.min_memory_gib * 1024**3 else None)
            if reason:
                args.stop_file.write_text(json.dumps({"reason": reason, "unix_ns": row["unix_ns"]}) + "\n")
                return 2
            time.sleep(max(0, args.interval_s - (time.monotonic() - tick)))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url-env", default="AF_DIAGNOSTIC_DATABASE_URL")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--stop-file", type=Path, required=True)
    parser.add_argument("--storage-path", required=True)
    parser.add_argument("--api-pid", type=int, default=0)
    parser.add_argument("--driver-pid", type=int, default=0)
    parser.add_argument("--duration-s", type=float, required=True)
    parser.add_argument("--interval-s", type=float, default=1.0)
    parser.add_argument("--min-free-disk-gib", type=float, default=12.0)
    parser.add_argument("--min-memory-gib", type=float, default=8.0)
    parser.add_argument("--disposable", action="store_true")
    options = parser.parse_args()
    if not 0.2 <= options.interval_s <= 10 or not 1 <= options.duration_s <= 7200:
        parser.error("interval must be 0.2..10 s and duration 1..7200 s")
    raise SystemExit(sample(options))
