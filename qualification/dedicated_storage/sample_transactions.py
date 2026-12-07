"""Read-only PostgreSQL transaction-age and wait sampler for both revisions."""

import argparse
import json
import os
import time
from pathlib import Path

import psycopg
import psutil
from psycopg.rows import dict_row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--duration-s", type=float, required=True)
    parser.add_argument("--interval-s", type=float, default=0.5)
    parser.add_argument("--storage-path", type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists() or not args.out.is_absolute():
        raise ValueError("output path must be new and absolute")
    if not 0.2 <= args.interval_s <= 2 or not 1 <= args.duration_s <= 7200:
        raise ValueError("sampler bounds exceeded")
    storage = args.storage_path.resolve(strict=True)
    mounts = sorted(psutil.disk_partitions(all=False), key=lambda item: len(item.mountpoint), reverse=True)
    mount = next((item for item in mounts if Path(item.mountpoint) == storage or
                  Path(item.mountpoint) in storage.parents), None)
    if mount is None:
        raise RuntimeError("declared storage mount not found")
    device = mount.device.rsplit("/", 1)[-1]
    dsn = os.environ["AF_DIAGNOSTIC_DATABASE_URL"]
    start = time.monotonic()
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row,
                         application_name="af_transaction_sampler") as conn, args.out.open("x") as sink:
        while time.monotonic() - start < args.duration_s:
            tick = time.monotonic()
            rows = conn.execute("""SELECT pid,state,wait_event_type,wait_event,
                            round((extract(epoch from clock_timestamp()-xact_start)*1000)::numeric,3) AS xact_age_ms,
                            round((extract(epoch from clock_timestamp()-query_start)*1000)::numeric,3) AS query_age_ms
                            FROM pg_stat_activity WHERE datname=current_database()
                            AND application_name NOT IN ('af_transaction_sampler','af_diagnostic_sampler')""").fetchall()
            disk = psutil.disk_io_counters(perdisk=True).get(device)
            if disk is None:
                raise RuntimeError("declared storage device I/O counters unavailable")
            sink.write(json.dumps({"unix_ns": time.time_ns(), "monotonic_ns": time.monotonic_ns(),
                                   "device": device, "device_io": disk._asdict(),
                                   "connections": [dict(row) for row in rows]}, default=str) + "\n")
            sink.flush()
            time.sleep(max(0, args.interval_s - (time.monotonic() - tick)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
