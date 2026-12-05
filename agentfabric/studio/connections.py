"""Connection registration and *real* verification (no status is ever assumed)."""

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import agentfabric as af
from agentfabric.storage import SCHEMA_VERSION, Store

from . import API_VERSION, FIXTURE_VERSION, RUNTIME_IDENTITY
from .db import epoch_sql, schema_version, tx
from .providers import EffectLedger
from .util import now_iso

NATIVE_CAPABILITIES = ["Observe", "Reproduce", "Test", "Govern", "Resume"]
SDK_CAPABILITIES = ["Observe"]


def worker_status(conn, settings):
    rows = conn.execute("SELECT id,heartbeat_ts,pid FROM workers").fetchall()
    now = conn.execute(f"SELECT {epoch_sql(conn)}").fetchone()[0]  # database clock, same as the heartbeats
    alive = [r for r in rows if now - r["heartbeat_ts"] <= settings.worker_stale_seconds]
    age = min((now - r["heartbeat_ts"] for r in rows), default=None)
    return {"alive": bool(alive), "count": len(alive), "last_heartbeat_age_s": None if age is None else round(age, 2)}


def _probe(name, fn):
    started = time.time()
    try:
        detail = fn()
        return {"id": name, "state": "pass", "detail": detail or "ok", "ms": round((time.time() - started) * 1000)}
    except Exception as exc:  # report the type only
        return {"id": name, "state": "fail", "detail": type(exc).__name__, "ms": round((time.time() - started) * 1000)}


def verify_native(conn, settings):
    def schema():
        v = schema_version(conn)
        assert v >= 1
        return f"control-plane schema v{v}"

    def storage():
        probe = settings.data_dir / f".probe-{time.time_ns()}"
        probe.write_text("x")
        probe.unlink()
        return "data directory is writable"

    def journal():
        with tempfile.TemporaryDirectory(dir=settings.data_dir) as tmp:
            with Store(Path(tmp) / "probe.db") as store:
                store.admit("probe", "probe-run", {"schema_version": 1, "name": "probe", "version": "1", "steps": [
                    {"id": "s", "tool": "t", "version": "1", "kind": "pure"}]}, {})
        return f"journal schema v{SCHEMA_VERSION} with durability settings enforced"

    def provider():
        with tempfile.TemporaryDirectory(dir=settings.data_dir) as tmp:
            ledger = EffectLedger(Path(tmp) / "p.db", name="probe")
            ledger.apply("probe", "x", 1)
        return "synthetic provider ledgers are writable"

    def child():
        out = subprocess.run([sys.executable, "-c", "import agentfabric.studio.scenarios"], timeout=20,
                             capture_output=True)
        assert out.returncode == 0
        return "child processes can be spawned for fault injection"

    def worker():
        status = worker_status(conn, settings)
        assert status["alive"], "no worker heartbeat"
        return f"{status['count']} worker(s) alive"

    checks = [_probe("control_plane", schema), _probe("storage", storage), _probe("journal", journal),
              _probe("providers", provider), _probe("process_spawn", child), _probe("worker", worker)]
    runtime_ok = all(c["state"] == "pass" for c in checks if c["id"] != "worker")
    worker_ok = next(c for c in checks if c["id"] == "worker")["state"] == "pass"
    status = "connected" if (runtime_ok and worker_ok) else ("degraded" if runtime_ok else "failed")
    return status, {"checks": checks, "runtime_identity": RUNTIME_IDENTITY, "api_version": API_VERSION,
                    "fixture_version": FIXTURE_VERSION, "verified_at": now_iso()}


def apply_verification(conn, connection_id, status, verification):
    with tx(conn):
        conn.execute("UPDATE connections SET status=?, verification_json=?, last_verified_at=? WHERE id=?",
                     (status, json.dumps(verification, sort_keys=True), now_iso(), connection_id))


def key_info(conn, row):
    """What the UI may show about a connection's credential. Never the secret, which is shown once at creation."""
    if not row["ingest_key_id"]:
        return {"state": "none", "created_at": None, "revoked_at": None, "previous_key_expires_at": None}
    key = conn.execute("SELECT created_at, revoked_at FROM api_keys WHERE id=?", (row["ingest_key_id"],)).fetchone()
    from .util import now_iso
    overlap = conn.execute("SELECT MAX(expires_at) FROM api_keys WHERE connection_id=? AND id!=? AND revoked_at IS NULL "
                           "AND expires_at > ?", (row["id"], row["ingest_key_id"], now_iso())).fetchone()[0]
    return {"state": "revoked" if key["revoked_at"] else "active", "created_at": key["created_at"],
            "revoked_at": key["revoked_at"], "previous_key_expires_at": overlap}


def view(row, conn=None):
    result = _view(row)
    if conn is not None:
        activity = conn.execute("SELECT observed_at FROM telemetry_connection_activity WHERE connection_id=? "
                                "ORDER BY observed_at DESC,receipt_id DESC LIMIT 1", (row["id"],)).fetchone()
        if activity and (result["last_event_at"] is None or activity["observed_at"] > result["last_event_at"]):
            result["last_event_at"] = activity["observed_at"]
    return {"ingest_key": key_info(conn, row) if conn is not None else None, **result}


def _view(row):
    return {"id": row["id"], "kind": row["kind"], "name": row["name"], "status": row["status"],
            "capabilities": json.loads(row["capabilities_json"]), "last_verified_at": row["last_verified_at"],
            "last_event_at": row["last_event_at"],
            "verification": json.loads(row["verification_json"]) if row["verification_json"] else None,
            "created_at": row["created_at"]}
