"""Version 1 native trace observations; never execution or business authority.

An OTLP export is committed atomically. Identity is workspace + native trace/span,
while a span can be observed through multiple authorized connections. The stored
record is a bounded, redacted normalization of native OTLP, not raw wire bytes.
"""

import json
import re

from . import otlp
from .db import tx
from .ingest import IngestError, connection_for_key
from .util import canonical_json, now_iso, redact, sha256_json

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
    accepted = duplicates = source_additions = conflicts = 0
    with tx(conn):
        for record in records:
            workspace, trace_id, span_id = principal.workspace_id, record["trace_id"], record["span_id"]
            now = now_iso()
            conn.execute("INSERT INTO telemetry_traces(workspace_id,trace_id,schema_version,created_at,updated_at) "
                         "VALUES (?,?,?,?,?) ON CONFLICT(workspace_id,trace_id) DO NOTHING",
                         (workspace, trace_id, SCHEMA_VERSION, now, now))
            digest = _record_hash(workspace, trace_id, span_id, record)
            old = conn.execute("SELECT record_hash FROM telemetry_spans WHERE workspace_id=? AND trace_id=? AND span_id=?",
                               (workspace, trace_id, span_id)).fetchone()
            if old is None:
                conn.execute("INSERT INTO telemetry_spans(workspace_id,trace_id,span_id,record_json,record_hash,received_at) "
                             "VALUES (?,?,?,?,?,?)", (workspace, trace_id, span_id, canonical_json(record), digest, now))
                accepted += 1
                conn.execute("UPDATE telemetry_traces SET span_count=span_count+1 WHERE workspace_id=? AND trace_id=?",
                             (workspace, trace_id))
            elif old["record_hash"] != digest:
                # First write wins and is never overwritten. The conflicting offer is recorded durably and reported to
                # the exporter as a rejected span; the rest of the export is committed (OTLP partial success), because
                # exporters drop a whole batch on a 4xx and would otherwise lose unrelated valid spans.
                conn.execute("INSERT INTO telemetry_span_conflicts(workspace_id,trace_id,span_id,connection_id,seen_at,"
                             "stored_hash,offered_hash,raw_sha256) VALUES (?,?,?,?,?,?,?,?)",
                             (workspace, trace_id, span_id, connection["id"], now, old["record_hash"], digest, raw_sha256))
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
            conn.execute("UPDATE telemetry_traces SET updated_at=? WHERE workspace_id=? AND trace_id=?",
                         (now, workspace, trace_id))
        if records:
            conn.execute("UPDATE connections SET status='receiving', last_event_at=? WHERE id=?",
                         (now_iso(), connection["id"]))
    return {"accepted": accepted, "duplicates": duplicates, "source_additions": source_additions,
            "rejected": rejected + conflicts, "invalid": rejected, "conflicts": conflicts, "schema_version": SCHEMA_VERSION}


def view(conn, workspace, trace_id, *, cursor=None, limit=MAX_READ_SPANS):
    """One page of a trace ordered by span id, resumable with ``next_cursor``.

    Keyset order is immutable (span ids never change), so a page boundary cannot shift while spans are still being
    ingested: no span is repeated and none that existed before the walk began is skipped. Spans that arrive behind the
    cursor after it has passed are not seen by that walk; ``total_span_count`` and ``as_of`` expose that so a caller
    can detect it by comparing them across pages.
    """
    if cursor is not None and not HEX_SPAN.fullmatch(cursor):
        raise IngestError("invalid_cursor", 422)
    trace = conn.execute("SELECT * FROM telemetry_traces WHERE workspace_id=? AND trace_id=?",
                         (workspace, trace_id)).fetchone()
    if trace is None:
        return None
    actual_count = conn.execute("SELECT COUNT(*) FROM telemetry_spans WHERE workspace_id=? AND trace_id=?",
                                (workspace, trace_id)).fetchone()[0]
    rows = conn.execute("SELECT * FROM telemetry_spans WHERE workspace_id=? AND trace_id=? AND span_id>? "
                        "ORDER BY span_id LIMIT ?", (workspace, trace_id, cursor or "", limit + 1)).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    complete_readback = cursor is None and not has_more
    conflicts = conn.execute("SELECT COUNT(*) FROM telemetry_span_conflicts WHERE workspace_id=? AND trace_id=?",
                             (workspace, trace_id)).fetchone()[0]
    spans, intact = [], trace["schema_version"] == SCHEMA_VERSION and trace["span_count"] == actual_count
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
            "span_count_returned": len(spans), "total_span_count": actual_count, "as_of": trace["updated_at"],
            "conflicting_offers": conflicts, "cursor": cursor,
            "next_cursor": spans[-1]["span_id"] if has_more and spans else None, "limit": limit,
            "complete_readback": complete_readback,
            "page_integrity_verified": intact, "integrity_verified": intact and complete_readback,
            "spans": spans}


def verify_trace(conn, workspace, trace_id):
    """Check every stored page and provenance row without constructing a giant response."""
    first = view(conn, workspace, trace_id)
    if first is None:
        return None
    total = first["total_span_count"]
    if total > 100_000:
        return {"trace_id": trace_id, "integrity_verified": False,
                "checked_spans": 0, "total_span_count": total, "reason": "verification_span_limit"}
    checked = 0
    intact = True
    page = first
    while True:
        checked += page["span_count_returned"]
        intact = intact and page["page_integrity_verified"]
        if page["next_cursor"] is None:
            break
        page = view(conn, workspace, trace_id, cursor=page["next_cursor"])
    return {"trace_id": trace_id, "integrity_verified": bool(intact and checked == total),
            "checked_spans": checked, "total_span_count": total,
            "trust_class": "telemetry_observation", "business_outcome": "unverified"}
