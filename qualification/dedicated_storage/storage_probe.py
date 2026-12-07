"""Ten-minute bounded sync-write and extent probe on an authorized dedicated SSD.

This is a device/filesystem comparison, not a substitute for PostgreSQL load.
The only file removed is the synthetic payload file this process creates.
"""

import argparse
import hashlib
import json
import os
import shutil
import time
from pathlib import Path

import psutil


def percentile(values, fraction):
    values = sorted(values)
    return values[min(len(values) - 1, max(0, int(len(values) * fraction + 0.999999) - 1))]


def pressure():
    try:
        return Path("/proc/pressure/io").read_text().splitlines()[0]
    except OSError:
        return None


def device_for(path):
    resolved = path.resolve()
    mounts = sorted(psutil.disk_partitions(all=False), key=lambda item: len(item.mountpoint), reverse=True)
    for mount in mounts:
        parent = Path(mount.mountpoint)
        if resolved == parent or parent in resolved.parents:
            return mount.device.rsplit("/", 1)[-1], mount.fstype
    raise RuntimeError("cannot identify storage device")


def write_json(path, obj):
    path.write_text(json.dumps(obj, sort_keys=True, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-path", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="new evidence directory on the declared filesystem")
    parser.add_argument("--min-free-gib", type=int, default=40)
    parser.add_argument("--min-memory-gib", type=int, default=8)
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--exclusive", action="store_true")
    args = parser.parse_args()
    if args.plan:
        print(json.dumps({"duration_s": 600, "scheduled_sync_writes_per_s": 40,
                          "sync_write_bytes": 16384, "extent_bytes_every_10_s": 1048576,
                          "max_payload_bytes": 1024**3, "min_free_gib": args.min_free_gib,
                          "min_memory_gib": args.min_memory_gib}, indent=2))
        return 0
    if not args.execute or not args.exclusive:
        raise SystemExit("refusing storage writes: --execute and --exclusive required")
    if args.min_free_gib < 40 or args.min_memory_gib < 8:
        raise ValueError("cannot lower safety guards")
    storage = args.storage_path.resolve(strict=True)
    out = args.out.resolve()
    if out.exists():
        raise FileExistsError("evidence directory already exists")
    if out.parent.stat().st_dev != storage.stat().st_dev:
        raise ValueError("evidence must be on the declared durable filesystem")
    if shutil.disk_usage(storage).free < args.min_free_gib * 2**30:
        raise RuntimeError("disk preflight failed")
    if psutil.virtual_memory().available < args.min_memory_gib * 2**30:
        raise RuntimeError("memory preflight failed")
    device, fs = device_for(storage)
    if fs not in ("ext4", "xfs"):
        raise ValueError("declared storage must be ext4 or XFS")
    out.mkdir(mode=0o700)
    payload_path = out / "disposable_payload.bin"
    samples = out / "operations.jsonl"
    host_samples = out / "host_samples.jsonl"
    payload = hashlib.sha256(b"agentfabric dedicated storage qualification").digest() * 512
    extent = b"\x00" * (1024 * 1024)
    count = 0
    bytes_written = 0
    start = time.monotonic()
    next_tick = start
    next_extent = start + 10
    next_host_sample = start
    stop_reason = None
    try:
        with payload_path.open("xb", buffering=0) as file, samples.open("x") as operations, \
                host_samples.open("x") as host:
            while True:
                now = time.monotonic()
                if now - start >= 600:
                    break
                if now >= next_host_sample:
                    disk = psutil.disk_io_counters(perdisk=True).get(device)
                    host.write(json.dumps({"unix_ns": time.time_ns(), "monotonic_ns": time.monotonic_ns(),
                                           "free_disk_bytes": shutil.disk_usage(storage).free,
                                           "available_memory_bytes": psutil.virtual_memory().available,
                                           "io_pressure": pressure(),
                                           "device_io": disk._asdict() if disk else None}) + "\n")
                    host.flush()
                    next_host_sample += 1
                if count % 40 == 0:
                    if shutil.disk_usage(storage).free < args.min_free_gib * 2**30:
                        stop_reason = "disk_below_guard"
                        break
                    if psutil.virtual_memory().available < args.min_memory_gib * 2**30:
                        stop_reason = "memory_below_guard"
                        break
                if bytes_written + len(payload) + len(extent) > 1024**3:
                    stop_reason = "payload_byte_cap"
                    break
                if now >= next_extent:
                    t0 = time.monotonic_ns()
                    file.write(extent)
                    file.flush()
                    os.fsync(file.fileno())
                    t1 = time.monotonic_ns()
                    operations.write(json.dumps({"kind": "extent", "unix_ns": time.time_ns(),
                                                 "duration_ms": (t1 - t0) / 1e6}) + "\n")
                    bytes_written += len(extent)
                    next_extent += 10
                delay_ms = max(0.0, (now - next_tick) * 1000)
                t0 = time.monotonic_ns()
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
                t1 = time.monotonic_ns()
                operations.write(json.dumps({"kind": "sync", "index": count,
                                             "unix_ns": time.time_ns(), "arrival_delay_ms": delay_ms,
                                             "duration_ms": (t1 - t0) / 1e6}) + "\n")
                if count % 40 == 0:
                    operations.flush()
                count += 1
                bytes_written += len(payload)
                next_tick += 1 / 40
                time.sleep(max(0, next_tick - time.monotonic()))
    finally:
        payload_path.unlink(missing_ok=True)
    rows = [json.loads(line) for line in samples.read_text().splitlines() if line]
    sync = [row["duration_ms"] for row in rows if row["kind"] == "sync"]
    ext = [row["duration_ms"] for row in rows if row["kind"] == "extent"]
    summary = {"device": device, "filesystem": fs, "duration_s": round(time.monotonic() - start, 3),
               "sync_operations": count, "extent_operations": len(ext), "bytes_written": bytes_written,
               "stop_reason": stop_reason, "sync_ms": {"p50": percentile(sync, .5),
                   "p95": percentile(sync, .95), "p99": percentile(sync, .99),
                   "p999": percentile(sync, .999), "max": max(sync)},
               "extent_ms": {"p95": percentile(ext, .95), "max": max(ext)} if ext else None}
    write_json(out / "summary.json", summary)
    print(json.dumps(summary, sort_keys=True))
    return 2 if stop_reason else 0


if __name__ == "__main__":
    raise SystemExit(main())
