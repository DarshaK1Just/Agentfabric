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
    """Version 1 commitment (legacy): does NOT cover timestamps, redaction, lateness or the execution's identity."""
    return sha256_json({"execution": execution_id, "seq": seq, "event_id": event_id, "kind": kind,
                        "payload_hash": payload_hash, "prev": prev})


def header_hash(execution):
    """Version 2: the execution's immutable identity, the genesis of its chain. Changing the agent, revision, connection or
    external id of an execution after the fact therefore breaks verification of every event."""
    return sha256_json({"v": 2, "type": "execution_header", "workspace": execution["workspace_id"],
                        "connection": execution["connection_id"], "external_id": execution["external_id"],
                        "agent": execution["agent"], "revision": execution["revision"]})


def event_hash_v2(execution_id, seq, event_id, kind, payload_hash, occurred_at, redacted, late, prev):
    return sha256_json({"v": 2, "execution": execution_id, "seq": seq, "event_id": event_id, "kind": kind,
                        "payload_hash": payload_hash, "occurred_at": occurred_at, "redacted": int(redacted),
                        "late": int(late), "prev": prev})


def _payload_of(row):
    """The canonical payload as originally committed: stored JSON minus the lateness marker added for display."""
    payload = json.loads(row["payload_json"])
    if row["late"] and isinstance(payload, dict):
        payload.pop("late", None)
    return payload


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
            if isinstance(payload, dict) and "late" in payload:
                raise IngestError("reserved_key", 422)  # "late" is the server's own marker; a client value would be ambiguous
            if len(canonical_json(payload)) > MAX_PAYLOAD_BYTES:
                raise IngestError("payload_too_large", 413)
            payload_hash = sha256_json({"kind": ev["kind"], "payload": payload})
            execution = conn.execute("SELECT * FROM external_executions WHERE connection_id=? AND external_id=?",
                                     (connection["id"], ev["execution_id"])).fetchone()
            if execution is None:
                if not ev.get("agent"):
                    raise IngestError("unknown_execution", 422)
                execution_id = new_id("ext")
                identity = {"workspace_id": principal.workspace_id, "connection_id": connection["id"],
                            "external_id": ev["execution_id"], "agent": ev["agent"], "revision": ev.get("revision")}
                conn.execute(
                    "INSERT INTO external_executions(id,workspace_id,connection_id,external_id,agent,revision,status,"
                    "started_at,updated_at,event_count,head_hash,commitment_version) VALUES (?,?,?,?,?,?, 'running', ?,?,0,?,2)",
                    (execution_id, principal.workspace_id, connection["id"], ev["execution_id"], ev["agent"],
                     ev.get("revision"), occurred, now_iso(), header_hash(identity)))
                execution = conn.execute("SELECT * FROM external_executions WHERE id=?", (execution_id,)).fetchone()
            else:
                # Immutable metadata: a later event may omit agent/revision but may never contradict what was recorded.
                if (ev.get("agent") not in (None, execution["agent"])) or (ev.get("revision") not in (None, execution["revision"])):
                    raise IngestError("execution_metadata_conflict", 409)
            existing = conn.execute("SELECT payload_hash, occurred_at FROM external_events WHERE execution_id=? AND event_id=?",
                                    (execution["id"], ev["event_id"])).fetchone()
            if existing is not None:
                # An exact retry is a duplicate. The SAME event id with a different payload, kind or time is a conflict.
                if existing["payload_hash"] != payload_hash or existing["occurred_at"] != occurred:
                    raise IngestError("event_conflict", 409)
                duplicates += 1
                continue
            # Real telemetry is delayed and reordered. An event that arrives after the execution
            # finished is kept, flagged ``late``, and never changes the recorded outcome.
            late = execution["status"] != "running"
            stored = {**payload, "late": True} if late else payload
            seq = execution["event_count"] + 1
            v2 = execution["commitment_version"] == 2
            digest = (event_hash_v2(execution["id"], seq, ev["event_id"], ev["kind"], payload_hash, occurred, was_redacted, late,
                                    execution["head_hash"]) if v2 else
                      _event_hash(execution["id"], seq, ev["event_id"], ev["kind"], payload_hash, execution["head_hash"]))
            conn.execute(
                "INSERT INTO external_events(execution_id,seq,event_id,kind,payload_json,payload_hash,redacted,"
                "occurred_at,received_at,prev_hash,hash,commitment_version,late) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (execution["id"], seq, ev["event_id"], ev["kind"], json.dumps(stored, sort_keys=True), payload_hash,
                 int(was_redacted), occurred, now_iso(), execution["head_hash"], digest, 2 if v2 else 1, int(late and v2)))
            status = execution["status"]
            if not late and ev["kind"] == "execution_finished":
                status = "failed" if payload.get("status") == "failed" else "succeeded"
            conn.execute("UPDATE external_executions SET event_count=?, head_hash=?, status=?, updated_at=? WHERE id=?",
                         (seq, digest, status, now_iso(), execution["id"]))
            accepted += 1
        conn.execute("UPDATE connections SET status='receiving', last_event_at=? WHERE id=?",
                     (now_iso(), connection["id"]))
    return {"accepted": accepted, "duplicates": duplicates}


def verify_execution(conn, execution_id):
    """Recompute every commitment from what is STORED and report exactly what does not hold.

    Nothing is taken from a stored hash column on trust: payload hashes are recomputed from the stored canonical payload,
    event hashes from that and the immutable metadata, the genesis from the execution's identity, and the projections
    (event count, head, status, start time) from the events. Version-1 rows cannot bind their metadata, so they are
    reported as ``legacy_commitment`` and are never ``ok``: historical evidence is not upgraded into trusted evidence."""
    execution = conn.execute("SELECT * FROM external_executions WHERE id=?", (execution_id,)).fetchone()
    if execution is None:
        return {"ok": False, "problems": ["execution_missing"], "commitment_version": None}
    version = execution["commitment_version"]
    problems = []
    rows = conn.execute("SELECT * FROM external_events WHERE execution_id=? ORDER BY seq", (execution_id,)).fetchall()
    prev = header_hash(execution) if version == 2 else ZERO
    status = "running"
    for expected_seq, row in enumerate(rows, start=1):
        if row["seq"] != expected_seq:
            problems.append("sequence_gap")
            break
        try:
            payload = _payload_of(row)
        except ValueError:
            problems.append("payload_unreadable")
            break
        if sha256_json({"kind": row["kind"], "payload": payload}) != row["payload_hash"]:
            problems.append("payload_does_not_match_commitment")
            break
        if row["prev_hash"] != prev:
            problems.append("chain_link_broken")
            break
        if version == 2:
            if row["commitment_version"] != 2:
                problems.append("mixed_commitment_versions")
                break
            expected = event_hash_v2(execution_id, row["seq"], row["event_id"], row["kind"], row["payload_hash"],
                                     row["occurred_at"], row["redacted"], row["late"], prev)
        else:
            expected = _event_hash(execution_id, row["seq"], row["event_id"], row["kind"], row["payload_hash"], prev)
        if row["hash"] != expected:
            problems.append("event_commitment_mismatch")
            break
        if not row["late"] and row["kind"] == "execution_finished" and status == "running":
            status = "failed" if payload.get("status") == "failed" else "succeeded"
        prev = row["hash"]
    if not problems:
        if execution["event_count"] != len(rows):
            problems.append("event_count_mismatch")
        if execution["head_hash"] != prev:
            problems.append("head_mismatch")
        if execution["status"] != status:
            problems.append("status_projection_mismatch")
        if rows and execution["started_at"] != rows[0]["occurred_at"]:
            problems.append("started_at_projection_mismatch")
    if version != 2:
        problems.append("legacy_commitment")
    return {"ok": not problems, "problems": problems, "commitment_version": version}


def chain_ok(conn, execution_id):
    return verify_execution(conn, execution_id)["ok"]


STALE_AFTER_SECONDS = 900


def _age_seconds(iso):
    from datetime import datetime, timezone
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds()
    except ValueError:
        return 0.0


def execution_view(conn, row, with_events=False):
    integrity = verify_execution(conn, row["id"])
    has_error = conn.execute("SELECT 1 FROM external_events WHERE execution_id=? AND kind='error' LIMIT 1",
                             (row["id"],)).fetchone() is not None
    view = {
        "id": row["id"], "external_id": row["external_id"], "agent": row["agent"], "revision": row["revision"],
        "status": row["status"], "has_error": has_error, "started_at": row["started_at"],
        "updated_at": row["updated_at"], "event_count": row["event_count"], "head_hash": row["head_hash"],
        "provenance": "observed_external", "chain_verified": integrity["ok"],
        "commitment_version": integrity["commitment_version"], "integrity_problems": integrity["problems"],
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
