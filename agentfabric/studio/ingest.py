"""Authenticated, idempotent ingestion of events from external agents.

These executions are *observed*: Studio records what the agent reported through
the SDK. It cannot replay, reproduce or control them, and never labels them as
governed or verified. Each execution keeps a server-side hash chain so later
tampering with stored events is detectable.
"""

import json
from datetime import datetime

from .db import tx
from .util import canonical_json, new_id, now_iso, redact, sha256_json

KINDS = ("execution_started", "tool_call", "tool_result", "approval", "error", "execution_finished")
MAX_PAYLOAD_BYTES = 16384
MAX_BATCH = 100
ZERO = "0" * 64


class IngestError(Exception):
    def __init__(self, code, status):
        super().__init__(code)
        self.code, self.status = code, status


def _parse_time(value):
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        raise IngestError("invalid_timestamp", 422) from None
    return value


def connection_for_key(conn, principal):
    # The current key, or a previous key still inside its rotation grace window (authenticate already enforced expiry).
    row = conn.execute("SELECT * FROM connections WHERE workspace_id=? AND (ingest_key_id=? OR id=("
                       "SELECT connection_id FROM api_keys WHERE id=?))",
                       (principal.workspace_id, principal.key_id, principal.key_id)).fetchone()
    if row is None:
        raise IngestError("no_connection_for_key", 403)
    return row


def _event_hash(execution_id, seq, event_id, kind, payload_hash, prev):
    return sha256_json({"execution": execution_id, "seq": seq, "event_id": event_id, "kind": kind,
                        "payload_hash": payload_hash, "prev": prev})


def ingest(conn, principal, events):
    if not events or len(events) > MAX_BATCH:
        raise IngestError("invalid_batch_size", 422)
    connection = connection_for_key(conn, principal)
    accepted = duplicates = 0
    with tx(conn):
        for ev in events:
            if ev["kind"] not in KINDS:
                raise IngestError("invalid_kind", 422)
            occurred = _parse_time(ev["occurred_at"])
            payload, was_redacted = redact(ev.get("payload") or {})
            if len(canonical_json(payload)) > MAX_PAYLOAD_BYTES:
                raise IngestError("payload_too_large", 413)
            payload_hash = sha256_json({"kind": ev["kind"], "payload": payload})
            execution = conn.execute("SELECT * FROM external_executions WHERE connection_id=? AND external_id=?",
                                     (connection["id"], ev["execution_id"])).fetchone()
            if execution is None:
                if not ev.get("agent"):
                    raise IngestError("unknown_execution", 422)
                execution_id = new_id("ext")
                conn.execute(
                    "INSERT INTO external_executions(id,workspace_id,connection_id,external_id,agent,revision,status,"
                    "started_at,updated_at,event_count,head_hash) VALUES (?,?,?,?,?,?, 'running', ?,?,0,?)",
                    (execution_id, principal.workspace_id, connection["id"], ev["execution_id"], ev["agent"],
                     ev.get("revision"), occurred, now_iso(), ZERO))
                execution = conn.execute("SELECT * FROM external_executions WHERE id=?", (execution_id,)).fetchone()
            existing = conn.execute("SELECT payload_hash FROM external_events WHERE execution_id=? AND event_id=?",
                                    (execution["id"], ev["event_id"])).fetchone()
            if existing is not None:
                if existing["payload_hash"] != payload_hash:
                    raise IngestError("event_conflict", 409)
                duplicates += 1
                continue
            # Real telemetry is delayed and reordered. An event that arrives after the execution
            # finished is kept, flagged ``late``, and never changes the recorded outcome.
            late = execution["status"] != "running"
            stored = {**payload, "late": True} if late else payload
            seq = execution["event_count"] + 1
            digest = _event_hash(execution["id"], seq, ev["event_id"], ev["kind"], payload_hash, execution["head_hash"])
            conn.execute(
                "INSERT INTO external_events(execution_id,seq,event_id,kind,payload_json,payload_hash,redacted,"
                "occurred_at,received_at,prev_hash,hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (execution["id"], seq, ev["event_id"], ev["kind"], json.dumps(stored, sort_keys=True), payload_hash,
                 int(was_redacted), occurred, now_iso(), execution["head_hash"], digest))
            status = execution["status"]
            if not late and ev["kind"] == "execution_finished":
                status = "failed" if payload.get("status") == "failed" else "succeeded"
            conn.execute("UPDATE external_executions SET event_count=?, head_hash=?, status=?, updated_at=? WHERE id=?",
                         (seq, digest, status, now_iso(), execution["id"]))
            accepted += 1
        conn.execute("UPDATE connections SET status='receiving', last_event_at=? WHERE id=?",
                     (now_iso(), connection["id"]))
    return {"accepted": accepted, "duplicates": duplicates}


def chain_ok(conn, execution_id):
    prev = ZERO
    rows = conn.execute("SELECT * FROM external_events WHERE execution_id=? ORDER BY seq", (execution_id,)).fetchall()
    for expected_seq, row in enumerate(rows, start=1):
        if row["seq"] != expected_seq or row["prev_hash"] != prev:
            return False
        if row["hash"] != _event_hash(execution_id, row["seq"], row["event_id"], row["kind"],
                                      row["payload_hash"], prev):
            return False
        prev = row["hash"]
    head = conn.execute("SELECT head_hash FROM external_executions WHERE id=?", (execution_id,)).fetchone()
    return bool(head) and head["head_hash"] == prev


STALE_AFTER_SECONDS = 900


def _age_seconds(iso):
    from datetime import datetime, timezone
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds()
    except ValueError:
        return 0.0


def execution_view(conn, row, with_events=False):
    has_error = conn.execute("SELECT 1 FROM external_events WHERE execution_id=? AND kind='error' LIMIT 1",
                             (row["id"],)).fetchone() is not None
    view = {
        "id": row["id"], "external_id": row["external_id"], "agent": row["agent"], "revision": row["revision"],
        "status": row["status"], "has_error": has_error, "started_at": row["started_at"],
        "updated_at": row["updated_at"], "event_count": row["event_count"], "head_hash": row["head_hash"],
        "provenance": "observed_external", "chain_verified": chain_ok(conn, row["id"]),
        "replayable": False, "controllable": False,
        # Missing data is reported, never papered over: an unfinished execution that has gone quiet
        # is "stale", and events that arrived after the outcome are counted.
        "stale": row["status"] == "running" and _age_seconds(row["updated_at"]) > STALE_AFTER_SECONDS,
        "late_events": conn.execute(
            "SELECT COUNT(*) FROM external_events WHERE execution_id=? AND payload_json LIKE '%\"late\": true%'",
            (row["id"],)).fetchone()[0],
    }
    if with_events:
        view["events"] = [
            {"seq": e["seq"], "event_id": e["event_id"], "kind": e["kind"], "payload": json.loads(e["payload_json"]),
             "redacted": bool(e["redacted"]), "occurred_at": e["occurred_at"], "hash": e["hash"]}
            for e in conn.execute("SELECT * FROM external_events WHERE execution_id=? ORDER BY seq", (row["id"],))]
    return view
