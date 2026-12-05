"""Version 1 native trace observations; never execution or business authority.

An OTLP export is committed atomically. Identity is workspace + native trace/span,
while a span can be observed through multiple authorized connections. The stored
record is a bounded, redacted normalization of native OTLP, not raw wire bytes.
"""

import json
import re

from . import otlp
from .db import is_postgres, tx
from .ingest import IngestError, connection_for_key
from . import incidents as legacy_incidents
from .util import canonical_json, new_id, now_iso, redact, sha256_json

SCHEMA_VERSION = 1
HEX_TRACE = re.compile(r"^[0-9a-f]{32}$")
HEX_SPAN = re.compile(r"^[0-9a-f]{16}$")
MAX_RECORD_BYTES = 64 * 1024
MAX_READ_SPANS = 1000


def _valid_id(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None and int(value, 16) != 0


def normalize(span, *, store_content=False):
    trace_id, span_id, parent = span["trace_id"], span["span_id"], span["parent_span_id"]
    if not _valid_id(trace_id, HEX_TRACE) or not _valid_id(span_id, HEX_SPAN):
        raise IngestError("invalid_span_identity", 422)
    if parent and (not _valid_id(parent, HEX_SPAN) or parent == span_id):
        raise IngestError("invalid_parent_span", 422)
    start, end = span["start_ns"], span["end_ns"]
    if not isinstance(start, int) or not isinstance(end, int) or start <= 0 or end < start:
        raise IngestError("invalid_span_time", 422)
    links = []
    for link in span.get("links", []):
        if not _valid_id(link["trace_id"], HEX_TRACE) or not _valid_id(link["span_id"], HEX_SPAN):
            raise IngestError("invalid_span_link", 422)
        links.append({"trace_id": link["trace_id"], "span_id": link["span_id"],
                      "attributes": otlp._clean_attributes(link["attributes"], store_content)})
    native_resource = span["resource"]
    service = native_resource.get("service.name")
    version = native_resource.get("service.version")
    if service is None:
        service = "unknown-service"
    if (not isinstance(service, str) or not 1 <= len(service) <= 128 or redact(service)[1]
            or (version is not None and (not isinstance(version, str) or len(version) > 128 or redact(version)[1]))):
        raise IngestError("invalid_service_identity", 422)
    resource = otlp._clean_attributes(native_resource, store_content)
    events = [{"time_ns": str(e["time_ns"]), "name": e["name"],
               "attributes": otlp._clean_attributes(e["attributes"], store_content)} for e in span["events"]]
    record = {"schema_version": SCHEMA_VERSION, "normalization": "otlp-trace-observation/v1",
              "trace_id": trace_id, "span_id": span_id, "parent_span_id": parent or None,
              "service_name": service, "service_version": version,
              "resource": resource, "resource_schema_url": span.get("resource_schema_url", ""),
              "scope": {"name": span["scope"], "version": span.get("scope_version", ""),
                        "attributes": otlp._clean_attributes(span.get("scope_attributes", {}), store_content),
                        "schema_url": span.get("scope_schema_url", "")},
              "name": span["name"], "kind": span["kind"], "start_ns": str(start), "end_ns": str(end),
              "status_code": span["status_code"], "status_message": span["status_message"],
              "flags": span.get("flags", 0), "attributes": otlp._clean_attributes(span["attributes"], store_content),
              "events": events, "links": links}
    if len(canonical_json(record)) > MAX_RECORD_BYTES:
        raise IngestError("span_record_too_large", 413)
    return record


def _record_hash(workspace, trace_id, span_id, record):
    return sha256_json({"v": 1, "workspace": workspace, "trace": trace_id, "span": span_id, "record": record})


def _source_hash(workspace, trace_id, span_id, connection, first_seen, raw_sha256):
    return sha256_json({"v": 1, "workspace": workspace, "trace": trace_id, "span": span_id,
                        "connection": connection, "first_seen": first_seen, "raw_sha256": raw_sha256})


MAX_CONFLICT_ROWS_PER_SPAN = 16  # distinct conflicting offers kept per span; further distinct offers only bump a counter
MAX_INCIDENT_EVIDENCE = 50


def _failure(record):
    """The observed failure of a span, or None. Status error or an exception event; never a business verdict."""
    events = record.get("events") or []
    exception = next((e for e in events if e.get("name") == "exception"), None)
    if record.get("status_code") != 2 and exception is None:
        return None
    attrs = (exception or {}).get("attributes") or {}
    error_type = str(attrs.get("exception.type") or "error")[:128]
    message = str(record.get("status_message") or attrs.get("exception.message") or "")[:300]
    return error_type, message


def _observe_incident(conn, workspace, record, now, counted):
    failure = _failure(record)
    if failure is None:
        return
    error_type, message = failure
    service, span_name = record["service_name"], record["name"]
    pattern = legacy_incidents.normalize_message(message)
    fingerprint = legacy_incidents.fingerprint(service, span_name, error_type, pattern)
    row = conn.execute("SELECT id FROM telemetry_incidents WHERE workspace_id=? AND fingerprint=?",
                       (workspace, fingerprint)).fetchone()
    if row is None:
        incident_id = "tinc_" + sha256_json({"w": workspace, "f": fingerprint})[:20]
        conn.execute("INSERT INTO telemetry_incidents(id,workspace_id,fingerprint,service_name,span_name,error_type,message,"
                     "occurrence_count,sample_trace_id,sample_span_id,first_seen_at,last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (incident_id, workspace, fingerprint, service, span_name, error_type, pattern, 0,
                      record["trace_id"], record["span_id"], now, now))
    else:
        incident_id = row["id"]
    if counted:  # only a newly stored span is an occurrence: a duplicate delivery never inflates the count
        conn.execute("UPDATE telemetry_incidents SET occurrence_count=occurrence_count+1, last_seen_at=?, status="
                     "CASE WHEN status='resolved' THEN 'open' ELSE status END WHERE id=?", (now, incident_id))
    have = conn.execute("SELECT COUNT(*) FROM telemetry_incident_spans WHERE workspace_id=? AND incident_id=?",
                        (workspace, incident_id)).fetchone()[0]
    if have < MAX_INCIDENT_EVIDENCE:
        conn.execute("INSERT INTO telemetry_incident_spans(workspace_id,incident_id,trace_id,span_id,service_name,observed_at) "
                     "VALUES (?,?,?,?,?,?) ON CONFLICT(workspace_id,incident_id,trace_id,span_id) DO NOTHING",
                     (workspace, incident_id, record["trace_id"], record["span_id"], service, now))


def _record_conflict(conn, workspace, trace_id, span_id, connection_id, stored_hash, offered_hash, raw_sha256, now):
    """Keep one row per distinct (connection, offered record); repeats only count. Distinct offers per span are capped."""
    updated = conn.execute("UPDATE telemetry_span_conflicts SET delivery_count=delivery_count+1, last_seen_at=? "
                           "WHERE workspace_id=? AND trace_id=? AND span_id=? AND connection_id=? AND offered_hash=?",
                           (now, workspace, trace_id, span_id, connection_id, offered_hash)).rowcount
    if updated:
        return
    kept = conn.execute("SELECT COUNT(*) FROM telemetry_span_conflicts WHERE workspace_id=? AND trace_id=? AND span_id=?",
                        (workspace, trace_id, span_id)).fetchone()[0]
    if kept >= MAX_CONFLICT_ROWS_PER_SPAN:
        conn.execute("UPDATE telemetry_spans SET conflict_overflow=conflict_overflow+1 "
                     "WHERE workspace_id=? AND trace_id=? AND span_id=?", (workspace, trace_id, span_id))
        return
    conn.execute("INSERT INTO telemetry_span_conflicts(workspace_id,trace_id,span_id,connection_id,offered_hash,stored_hash,"
                 "first_seen_at,last_seen_at,delivery_count,first_raw_sha256) VALUES (?,?,?,?,?,?,?,?,1,?)",
                 (workspace, trace_id, span_id, connection_id, offered_hash, stored_hash, now, now, raw_sha256))


def _bulk_new_trace(conn, workspace, connection_id, records, raw_sha256, prepared=None):
    """Insert one all-new trace export in four set-based writes under the caller's transaction.

    Return False when any span already exists so the ordinary duplicate/conflict
    path retains its exact partial-success and source-attribution behavior.
    """
    trace_id = records[0]["trace_id"]
    span_ids = [record["span_id"] for record in records]
    now = now_iso()
    conn.execute("INSERT INTO telemetry_traces(workspace_id,trace_id,schema_version,created_at,updated_at) "
                 "VALUES (?,?,?,?,?) ON CONFLICT(workspace_id,trace_id) DO NOTHING",
                 (workspace, trace_id, SCHEMA_VERSION, now, now))
    placeholders = ",".join("?" for _ in span_ids)
    old = conn.execute("SELECT span_id FROM telemetry_spans WHERE workspace_id=? AND trace_id=? AND span_id IN (" +
                       placeholders + ")", (workspace, trace_id, *span_ids)).fetchone()
    if old is not None:
        return False
    end_seq = conn.execute("UPDATE telemetry_traces SET ingest_seq=ingest_seq+?, span_count=span_count+?, updated_at=? "
                           "WHERE workspace_id=? AND trace_id=? RETURNING ingest_seq",
                           (len(records), len(records), now, workspace, trace_id)).fetchone()[0]
    span_rows, source_rows = [], []
    for offset, record in enumerate(records):
        span_id = record["span_id"]
        serialized, digest = prepared[offset] if prepared is not None else (canonical_json(record), _record_hash(workspace, trace_id, span_id, record))
        span_rows.extend((workspace, trace_id, span_id, serialized,
                          digest, now,
                          end_seq - len(records) + 1 + offset, 1))
        source_rows.extend((workspace, trace_id, span_id, connection_id, now, raw_sha256,
                            _source_hash(workspace, trace_id, span_id, connection_id, now, raw_sha256)))
    conn.execute("INSERT INTO telemetry_spans(workspace_id,trace_id,span_id,record_json,record_hash,received_at,"
                 "ingest_seq,source_count) VALUES " + ",".join(["(?,?,?,?,?,?,?,?)"] * len(records)), span_rows)
    conn.execute("INSERT INTO telemetry_span_sources(workspace_id,trace_id,span_id,connection_id,first_seen_at,"
                 "raw_sha256,source_hash) VALUES " + ",".join(["(?,?,?,?,?,?,?)"] * len(records)), source_rows)
    for record in records:
        _observe_incident(conn, workspace, record, now, counted=True)
    return True


def ingest(conn, principal, spans, *, store_content=False, raw_sha256=""):
    if len(spans) > otlp.MAX_SPANS:
        raise IngestError("too_many_spans", 413)
    connection = connection_for_key(conn, principal)
    records, rejected = [], 0
    for span in spans:
        try:
            records.append(normalize(span, store_content=store_content))
        except IngestError as exc:
            if exc.status not in (413, 422):
                raise
            rejected += 1
    workspace = principal.workspace_id
    prepared = [(canonical_json(record), _record_hash(workspace, record["trace_id"], record["span_id"], record))
                for record in records]
    accepted = duplicates = source_additions = conflicts = 0
    with tx(conn, observation=True):
        if getattr(conn, "dialect", None) == "postgres":
            for trace_id in sorted({record["trace_id"] for record in records}):
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (f"telemetry:{workspace}:{trace_id}",))
            incident_keys = set()
            for record in records:
                failure = _failure(record)
                if failure is not None:
                    error_type, message = failure
                    pattern = legacy_incidents.normalize_message(message)
                    fingerprint = legacy_incidents.fingerprint(record["service_name"], record["name"], error_type, pattern)
                    incident_keys.add(f"telemetry-incident:{workspace}:{fingerprint}")
            for key in sorted(incident_keys):
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (key,))
        bulk = (is_postgres(conn) and len(records) > 1 and
                len({record["trace_id"] for record in records}) == 1 and
                len({record["span_id"] for record in records}) == len(records) and
                _bulk_new_trace(conn, workspace, connection["id"], records, raw_sha256, prepared))
        if bulk:
            accepted = source_additions = len(records)
        else:
            seen_traces = set()
            updated_traces = {}
            for record, (serialized, digest) in zip(records, prepared):
                workspace, trace_id, span_id = principal.workspace_id, record["trace_id"], record["span_id"]
                now = now_iso()
                if trace_id not in seen_traces:
                    conn.execute("INSERT INTO telemetry_traces(workspace_id,trace_id,schema_version,created_at,updated_at) "
                                 "VALUES (?,?,?,?,?) ON CONFLICT(workspace_id,trace_id) DO NOTHING",
                                 (workspace, trace_id, SCHEMA_VERSION, now, now))
                    seen_traces.add(trace_id)
                old = conn.execute("SELECT record_hash FROM telemetry_spans WHERE workspace_id=? AND trace_id=? AND span_id=?",
                                   (workspace, trace_id, span_id)).fetchone()
                if old is None:
                    # The counter update takes the trace row lock, so same-trace exports commit in sequence order: a reader
                    # that sees watermark W sees exactly the spans numbered 1..W, never a gap.
                    conn.execute("UPDATE telemetry_traces SET ingest_seq=ingest_seq+1, span_count=span_count+1 "
                                 "WHERE workspace_id=? AND trace_id=?", (workspace, trace_id))
                    seq = conn.execute("SELECT ingest_seq FROM telemetry_traces WHERE workspace_id=? AND trace_id=?",
                                       (workspace, trace_id)).fetchone()[0]
                    conn.execute("INSERT INTO telemetry_spans(workspace_id,trace_id,span_id,record_json,record_hash,received_at,ingest_seq) "
                                 "VALUES (?,?,?,?,?,?,?)", (workspace, trace_id, span_id, serialized, digest, now, seq))
                    accepted += 1
                    _observe_incident(conn, workspace, record, now, counted=True)
                elif old["record_hash"] != digest:
                    # First write wins and is never overwritten. The offer is recorded (bounded) and reported as rejected;
                    # the rest of the export is committed because exporters drop a whole batch on a 4xx.
                    _record_conflict(conn, workspace, trace_id, span_id, connection["id"], old["record_hash"], digest, raw_sha256, now)
                    conflicts += 1
                    continue
                else:
                    duplicates += 1
                source = conn.execute("SELECT 1 FROM telemetry_span_sources WHERE workspace_id=? AND trace_id=? "
                                      "AND span_id=? AND connection_id=?", (workspace, trace_id, span_id, connection["id"])).fetchone()
                if source is None:
                    conn.execute("INSERT INTO telemetry_span_sources(workspace_id,trace_id,span_id,connection_id,first_seen_at,raw_sha256,source_hash) "
                                 "VALUES (?,?,?,?,?,?,?)", (workspace, trace_id, span_id, connection["id"], now, raw_sha256,
                                                             _source_hash(workspace, trace_id, span_id, connection["id"], now, raw_sha256)))
                    source_additions += 1
                    conn.execute("UPDATE telemetry_spans SET source_count=source_count+1 "
                                 "WHERE workspace_id=? AND trace_id=? AND span_id=?", (workspace, trace_id, span_id))
                updated_traces[trace_id] = now
            for trace_id, updated_at in updated_traces.items():
                conn.execute("UPDATE telemetry_traces SET updated_at=? WHERE workspace_id=? AND trace_id=?",
                             (updated_at, principal.workspace_id, trace_id))
        if records:
            # A durable receipt preserves immediate last-event visibility for
            # duplicates/conflicts without rewriting one hot connection row on
            # every export. The status row changes only on a state transition.
            conn.execute("INSERT INTO telemetry_connection_activity(connection_id,observed_at,receipt_id) VALUES (?,?,?)",
                         (connection["id"], now_iso(), new_id("recv")))
            conn.execute("UPDATE connections SET status='receiving' WHERE id=? AND status<>'receiving'",
                         (connection["id"],))
    return {"accepted": accepted, "duplicates": duplicates, "source_additions": source_additions,
            "rejected": rejected + conflicts, "invalid": rejected, "conflicts": conflicts, "schema_version": SCHEMA_VERSION}


def view(conn, workspace, trace_id, *, after=0, watermark=None, limit=MAX_READ_SPANS):
    """One page of a trace as of a fixed watermark.

    Contract. Every stored span has an ingest sequence 1..N, assigned under the trace row lock, so commits are in order
    and a watermark W names exactly the spans 1..W. A walk starts without ``watermark`` (the server pins the current
    one), then passes the returned ``watermark`` with ``after=next_after`` until ``next_after`` is null. That walk
    returns every span <= W exactly once; concurrent ingestion only adds spans > W. ``newer_available`` says whether
    spans beyond W exist now and ``continue_from`` (= W) starts the next walk, so incremental readers omit nothing.
    """
    trace = conn.execute("SELECT * FROM telemetry_traces WHERE workspace_id=? AND trace_id=?",
                         (workspace, trace_id)).fetchone()
    if trace is None:
        return None
    current = trace["ingest_seq"]
    if watermark is None:
        watermark = current
    elif watermark > current or watermark < 0 or after < 0 or after > watermark:
        raise IngestError("invalid_continuation", 422)
    rows = conn.execute("SELECT * FROM telemetry_spans WHERE workspace_id=? AND trace_id=? AND ingest_seq>? AND ingest_seq<=? "
                        "ORDER BY ingest_seq LIMIT ?", (workspace, trace_id, after, watermark, limit + 1)).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    in_snapshot = conn.execute("SELECT COUNT(*) FROM telemetry_spans WHERE workspace_id=? AND trace_id=? AND ingest_seq<=?",
                               (workspace, trace_id, watermark)).fetchone()[0]
    complete_readback = after == 0 and not has_more
    conflicts = conn.execute("SELECT COALESCE(SUM(delivery_count),0) FROM telemetry_span_conflicts WHERE workspace_id=? AND trace_id=?",
                             (workspace, trace_id)).fetchone()[0] + conn.execute(
        "SELECT COALESCE(SUM(conflict_overflow),0) FROM telemetry_spans WHERE workspace_id=? AND trace_id=?",
        (workspace, trace_id)).fetchone()[0]
    spans, intact = [], trace["schema_version"] == SCHEMA_VERSION and in_snapshot == watermark
    for row in rows:
        try:
            record = json.loads(row["record_json"])
        except (ValueError, TypeError):
            intact = False
            continue
        if _record_hash(workspace, trace_id, row["span_id"], record) != row["record_hash"]:
            intact = False
        sources = conn.execute("SELECT connection_id,first_seen_at,raw_sha256,source_hash FROM telemetry_span_sources "
                               "WHERE workspace_id=? AND trace_id=? AND span_id=? ORDER BY connection_id",
                               (workspace, trace_id, row["span_id"])).fetchall()
        if len(sources) != row["source_count"] or not sources:
            intact = False
        for source in sources:
            if _source_hash(workspace, trace_id, row["span_id"], source["connection_id"], source["first_seen_at"], source["raw_sha256"]) != source["source_hash"]:
                intact = False
        record["ingest_seq"] = row["ingest_seq"]
        record["source_connections"] = [s["connection_id"] for s in sources]
        record["source_exports"] = [{"connection_id": s["connection_id"], "first_seen_at": s["first_seen_at"],
                                    "raw_sha256": s["raw_sha256"]} for s in sources]
        record["received_at"] = row["received_at"]
        spans.append(record)
    ids = {s["span_id"] for s in spans}
    roots = [s for s in spans if s["parent_span_id"] is None]
    missing = sorted({s["parent_span_id"] for s in spans if s["parent_span_id"] and s["parent_span_id"] not in ids})
    structure = "connected" if roots and not missing and complete_readback else "partial"
    return {"trace_id": trace_id, "workspace_id": workspace, "trust_class": "telemetry_observation",
            "schema_version": trace["schema_version"], "normalization": "otlp-trace-observation/v1",
            "business_outcome": "unverified", "completion": "unknown", "structure": structure,
            "root_spans_seen": len(roots), "missing_parent_span_ids": missing,
            "span_count_returned": len(spans), "total_span_count": in_snapshot, "as_of": trace["updated_at"],
            "watermark": watermark, "after": after, "next_after": spans[-1]["ingest_seq"] if has_more and spans else None,
            "newer_available": current > watermark, "continue_from": watermark,
            "conflicting_offers": int(conflicts), "limit": limit, "complete_readback": complete_readback,
            "page_integrity_verified": intact, "integrity_verified": intact and complete_readback,
            "spans": spans}


def verify_trace(conn, workspace, trace_id):
    """Check every stored page and provenance row of one snapshot without constructing a giant response."""
    first = view(conn, workspace, trace_id)
    if first is None:
        return None
    total = first["total_span_count"]
    if total > 100_000:
        return {"trace_id": trace_id, "integrity_verified": False,
                "checked_spans": 0, "total_span_count": total, "reason": "verification_span_limit"}
    checked, intact, page = 0, True, first
    while True:
        checked += page["span_count_returned"]
        intact = intact and page["page_integrity_verified"]
        if page["next_after"] is None:
            break
        page = view(conn, workspace, trace_id, after=page["next_after"], watermark=first["watermark"])
    return {"trace_id": trace_id, "integrity_verified": bool(intact and checked == total),
            "checked_spans": checked, "total_span_count": total, "watermark": first["watermark"],
            "trust_class": "telemetry_observation", "business_outcome": "unverified"}


# ---------------------------------------------------------------- observed incidents
def _span_row(conn, workspace, trace_id, span_id):
    row = conn.execute("SELECT record_json FROM telemetry_spans WHERE workspace_id=? AND trace_id=? AND span_id=?",
                       (workspace, trace_id, span_id)).fetchone()
    return json.loads(row["record_json"]) if row else None


def incident_summary(row):
    return {"id": row["id"], "classification": "observed_service_error", "evidence_class": "telemetry_observation",
            "business_outcome": "unverified", "service_name": row["service_name"], "span_name": row["span_name"],
            "error_type": row["error_type"], "message": row["message"], "status": row["status"],
            "occurrence_count": row["occurrence_count"], "sample_trace_id": row["sample_trace_id"],
            "sample_span_id": row["sample_span_id"], "first_seen_at": row["first_seen_at"], "last_seen_at": row["last_seen_at"]}


def list_incidents(conn, workspace, *, status=None, service=None, limit=100):
    sql, args = "SELECT * FROM telemetry_incidents WHERE workspace_id=?", [workspace]
    if status:
        sql, args = sql + " AND status=?", args + [status]
    if service:
        sql, args = sql + " AND service_name=?", args + [service]
    rows = conn.execute(sql + " ORDER BY last_seen_at DESC, id LIMIT ?", args + [limit]).fetchall()
    return [incident_summary(r) for r in rows]


def incident_detail(conn, workspace, incident_id):
    """Evidence view. Reports what was observed and what is not known; it asserts no cause and no business outcome."""
    row = conn.execute("SELECT * FROM telemetry_incidents WHERE id=? AND workspace_id=?", (incident_id, workspace)).fetchone()
    if row is None:
        return None
    refs = conn.execute("SELECT trace_id,span_id,service_name,observed_at FROM telemetry_incident_spans "
                        "WHERE workspace_id=? AND incident_id=? ORDER BY observed_at,trace_id,span_id", (workspace, incident_id)).fetchall()
    evidence, uncertainty = [], ["Observed in telemetry only: no independent check of the business outcome was made.",
                                 "Which span is the root cause is not established; ancestry shows where the error was seen."]
    for ref in refs:
        record = _span_row(conn, workspace, ref["trace_id"], ref["span_id"])
        ancestry, seen, parent, broken = [], {ref["span_id"]}, record["parent_span_id"] if record else None, False
        while parent:
            ancestor = _span_row(conn, workspace, ref["trace_id"], parent)
            if ancestor is None:
                broken = True
                break
            if parent in seen or len(ancestry) >= 64:
                break
            seen.add(parent)
            ancestry.append({"span_id": parent, "service_name": ancestor["service_name"], "name": ancestor["name"],
                             "status_code": ancestor["status_code"], "error_observed": _failure(ancestor) is not None})
            parent = ancestor["parent_span_id"]
        services = sorted({a["service_name"] for a in ancestry} | {ref["service_name"]})
        evidence.append({"trace_id": ref["trace_id"], "span_id": ref["span_id"], "service_name": ref["service_name"],
                         "observed_at": ref["observed_at"], "ancestry": ancestry, "ancestry_complete": not broken,
                         "services_in_chain": services,
                         "errors_in_ancestry": [a["span_id"] for a in ancestry if a["error_observed"]]})
        if broken:
            uncertainty.append(f"Trace {ref['trace_id']}: a parent span was never observed, so the chain is incomplete.")
    if row["occurrence_count"] > len(refs):
        uncertainty.append(f"Only the first {len(refs)} of {row['occurrence_count']} occurrences are kept as evidence.")
    return {**incident_summary(row), "evidence": evidence, "uncertainty": uncertainty,
            "cause": "not_established", "verification": "none"}
