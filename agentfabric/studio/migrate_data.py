"""Copy a SQLite control plane into an empty PostgreSQL database, atomically and with verification.

* The target must be empty (every table). Nothing is merged and nothing is overwritten.
* The whole copy runs in ONE transaction. Any mismatch rolls the target back to empty.
* Verification is per table: row count plus an order-independent digest of every row, computed on both sides from
  the values actually read back (so a type or encoding change would be caught, not assumed away).
* The source is opened read-only and is never modified. It must already be at this build's schema version.
  API and workers must be stopped for cutover; a source write observed during the copy fails closed.
* Only the control-plane database moves. Execution journals and run directories live on the filesystem
  (AGENTFABRIC_DATA_DIR) and must be copied separately; the evidence rows reference them by path and digest.
"""
import hashlib
import json
import sqlite3
import urllib.parse
from contextlib import closing

from . import pgdb
from .db import MIGRATIONS, connect, migrate, schema_version

BATCH = 500


class MigrationError(Exception):
    pass


def _tables(src):
    return [r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]


def _order(src, tables):
    """Parents before children, from the declared foreign keys."""
    deps = {t: {r[2] for r in src.execute(f"PRAGMA foreign_key_list({t})") if r[2] != t} for t in tables}
    ordered, remaining = [], set(tables)
    while remaining:
        ready = sorted(t for t in remaining if not (deps[t] & remaining))
        if not ready:
            raise MigrationError("cyclic foreign keys; cannot order tables")
        ordered.extend(ready)
        remaining -= set(ready)
    return ordered


def _digest(rows):
    total = 0
    for values in rows:
        total = (total + int.from_bytes(hashlib.sha256(json.dumps(list(values), default=str).encode()).digest(), "big")) % (1 << 256)
    return f"{total:064x}"


def _scalar_rows(cursor):
    return (tuple(row) for row in cursor)


def copy_sqlite_to_postgres(sqlite_path, postgres_url):
    """Returns ``{"tables": {name: {"rows": n, "digest": ...}}, "rows": total}``; raises MigrationError on any problem."""
    if not pgdb.is_url(postgres_url):
        raise MigrationError("the target must be a postgresql:// URL")
    src = sqlite3.connect("file:" + urllib.parse.quote(str(sqlite_path)) + "?mode=ro", uri=True)
    with closing(src):
        # Pin one source snapshot. Without this, a worker heartbeat can change
        # workers between the row copy and the second digest read.
        src.execute("BEGIN")
        src.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        source_version = src.execute("PRAGMA data_version").fetchone()[0]
        if src.execute("PRAGMA user_version").fetchone()[0] != len(MIGRATIONS):
            raise MigrationError("the source is not at this build's schema version; open it once with this build first")
        tables = [t for t in _order(src, _tables(src))]
        target = connect(postgres_url)
        with closing(target):
            migrate(target)
            if schema_version(target) != len(MIGRATIONS):
                raise MigrationError("the target schema is not at this build's version")
            report = {}
            target.execute("BEGIN IMMEDIATE")
            try:
                for table in tables:
                    if target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
                        raise MigrationError(f"the target is not empty (table {table} has rows)")
                for table in tables:
                    columns = [r[1] for r in src.execute(f"PRAGMA table_info({table})")]
                    names = ",".join(columns)
                    marks = ",".join("?" for _ in columns)
                    cursor = src.execute(f"SELECT {names} FROM {table}")
                    count = 0
                    while True:
                        chunk = cursor.fetchmany(BATCH)
                        if not chunk:
                            break
                        for values in chunk:
                            target.execute(f"INSERT INTO {table}({names}) VALUES ({marks})", tuple(values))
                        count += len(chunk)
                    src_digest = _digest(_scalar_rows(src.execute(f"SELECT {names} FROM {table}")))
                    dst_digest = _digest(_scalar_rows(target.execute(f"SELECT {names} FROM {table}")))
                    dst_count = target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    if dst_count != count or dst_digest != src_digest:
                        raise MigrationError(f"verification failed for table {table}: copied {count}, target has {dst_count}")
                    report[table] = {"rows": count, "digest": dst_digest}
                if "audit_log" in report and report["audit_log"]["rows"]:
                    target.execute("SELECT setval(pg_get_serial_sequence('audit_log','id'), (SELECT MAX(id) FROM audit_log))")
                src.execute("COMMIT")
                if src.execute("PRAGMA data_version").fetchone()[0] != source_version:
                    raise MigrationError("SQLite source changed during copy; stop API and workers and retry")
                target.execute("COMMIT")
            except BaseException:
                target.execute("ROLLBACK")
                raise
    return {"tables": report, "rows": sum(t["rows"] for t in report.values())}
