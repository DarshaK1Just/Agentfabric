"""Incremental projection of native observations into the evidence relationship model.

Entities (service, model, tool, dependency), directed service-to-service edges and service versions are derived from
stored spans exactly once per span: each trace has a checkpoint (the ingest sequence already projected) that moves in the
same transaction as the counters, so a crash or a re-run cannot double count. Projection is deliberately *not* part of
ingestion; it runs on demand before an intelligence read, bounded by ``max_spans``.

A child whose parent has not been observed yet is parked in ``intel_pending`` and its edge is created when the parent
arrives, so split exports and late spans do not lose dependencies.
"""
import json

from .db import tx
from .telemetry import _failure
from .util import now_iso

MODEL_KEYS = ("gen_ai.request.model", "llm.model_name", "gen_ai.response.model")
TOOL_KEYS = ("gen_ai.tool.name", "tool.name", "mcp.tool.name")
DEPENDENCY_KEYS = ("db.system", "messaging.system", "rpc.system")


def number(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def attribute(record, keys):
    attrs = record.get("attributes") or {}
    for key in keys:
        if attrs.get(key) not in (None, ""):
            return str(attrs[key])[:128]
    return None


def duration(record):
    return max(number(record["end_ns"]) - number(record["start_ns"]), 0)


def _bump_entity(conn, ws, kind, name, record, failed, now):
    attrs = record.get("attributes") or {}
    conn.execute(
        "INSERT INTO intel_entities(workspace_id,kind,name,spans,errors,duration_ns_total,input_tokens,output_tokens,first_seen,last_seen) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(workspace_id,kind,name) DO UPDATE SET spans=intel_entities.spans+1, errors=intel_entities.errors+excluded.errors, "
        "duration_ns_total=intel_entities.duration_ns_total+excluded.duration_ns_total, input_tokens=intel_entities.input_tokens+excluded.input_tokens, "
        "output_tokens=intel_entities.output_tokens+excluded.output_tokens, last_seen=excluded.last_seen",
        (ws, kind, name, 1, int(failed), duration(record), number(attrs.get("gen_ai.usage.input_tokens")) if kind == "model" else 0,
         number(attrs.get("gen_ai.usage.output_tokens")) if kind == "model" else 0, now, now))


def _bump_edge(conn, ws, src, dst, failed, dur, trace_id, now):
    conn.execute(
        "INSERT INTO intel_edges(workspace_id,src,dst,calls,errors,duration_ns_total,first_seen,last_seen,sample_trace_id) "
        "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(workspace_id,src,dst) DO UPDATE SET calls=intel_edges.calls+1, errors=intel_edges.errors+excluded.errors, "
        "duration_ns_total=intel_edges.duration_ns_total+excluded.duration_ns_total, last_seen=excluded.last_seen",
        (ws, src, dst, 1, int(failed), dur, now, now, trace_id))


def _project_trace(conn, ws, trace_id, from_seq, to_seq, now):
    """Project spans (from_seq, to_seq] of one trace, once.

    Ownership: the trace is locked for the whole transaction (one writer per trace on PostgreSQL via an advisory key; every writer on
    SQLite). Inside the lock the checkpoint is read again and the range starts at whichever is later, the caller's idea or the
    checkpoint, so a run that selected pending work before another run finished it projects nothing twice. The checkpoint only moves
    forward and moves in the same transaction as the counters."""
    local = {}
    with tx(conn, key=f"intel:{ws}:{trace_id}"):
        done = conn.execute("SELECT projected_seq FROM intel_checkpoint WHERE workspace_id=? AND trace_id=?", (ws, trace_id)).fetchone()
        from_seq = max(from_seq, done["projected_seq"] if done else 0)
        if from_seq >= to_seq:
            return 0
        rows = conn.execute("SELECT span_id,record_json,ingest_seq FROM telemetry_spans WHERE workspace_id=? AND trace_id=? "
                            "AND ingest_seq>? AND ingest_seq<=? ORDER BY ingest_seq", (ws, trace_id, from_seq, to_seq)).fetchall()
        root = conn.execute("SELECT record_json FROM telemetry_spans WHERE workspace_id=? AND trace_id=? AND record_json LIKE ? LIMIT 1",
                            (ws, trace_id, '%"parent_span_id":null%')).fetchone()
        stratum = (json.loads(root["record_json"])["name"][:128] if root else "") or "*"
        for row in rows:
            record = json.loads(row["record_json"])
            local[row["span_id"]] = record
            failed = _failure(record) is not None
            service = record["service_name"]
            _bump_entity(conn, ws, "service", service, record, failed, now)
            for kind, keys in (("model", MODEL_KEYS), ("tool", TOOL_KEYS), ("dependency", DEPENDENCY_KEYS)):
                name = attribute(record, keys)
                if name:
                    _bump_entity(conn, ws, kind, name, record, failed, now)
            version = record.get("service_version")
            if version:
                start_ns = number(record["start_ns"])
                conn.execute(
                    "INSERT INTO intel_service_versions(workspace_id,service,version,spans,errors,first_seen,last_seen,first_seen_ns,last_seen_ns) "
                    "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(workspace_id,service,version) DO UPDATE SET spans=intel_service_versions.spans+1, "
                    "errors=intel_service_versions.errors+excluded.errors, last_seen=excluded.last_seen, "
                    "first_seen_ns=CASE WHEN excluded.first_seen_ns<intel_service_versions.first_seen_ns THEN excluded.first_seen_ns ELSE intel_service_versions.first_seen_ns END, "
                    "last_seen_ns=CASE WHEN excluded.last_seen_ns>intel_service_versions.last_seen_ns THEN excluded.last_seen_ns ELSE intel_service_versions.last_seen_ns END",
                    (ws, service, str(version)[:128], 1, int(failed), now, now, start_ns, start_ns))
                # The unit for impact statistics is the trace: one row per (service, version, trace), failed if any of its spans failed,
                # stratified by the trace's root operation so workload mix can be controlled for.
                conn.execute(
                    "INSERT INTO intel_version_traces(workspace_id,service,version,trace_id,stratum,failed,first_seen_ns) VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(workspace_id,service,version,trace_id) DO UPDATE SET "
                    "failed=CASE WHEN excluded.failed=1 THEN 1 ELSE intel_version_traces.failed END, "
                    "stratum=CASE WHEN intel_version_traces.stratum='*' THEN excluded.stratum ELSE intel_version_traces.stratum END, "
                    "first_seen_ns=CASE WHEN excluded.first_seen_ns<intel_version_traces.first_seen_ns THEN excluded.first_seen_ns ELSE intel_version_traces.first_seen_ns END",
                    (ws, service, str(version)[:128], trace_id, stratum, int(failed), start_ns))
            parent = record.get("parent_span_id")
            if parent:
                found = local.get(parent)
                if found is None:
                    stored = conn.execute("SELECT record_json FROM telemetry_spans WHERE workspace_id=? AND trace_id=? AND span_id=?",
                                          (ws, trace_id, parent)).fetchone()
                    found = json.loads(stored["record_json"]) if stored else None
                if found is None:
                    conn.execute("INSERT INTO intel_pending(workspace_id,trace_id,child_span_id,parent_span_id,child_service,child_error,"
                                 "child_duration_ns) VALUES (?,?,?,?,?,?,?) ON CONFLICT(workspace_id,trace_id,child_span_id) DO NOTHING",
                                 (ws, trace_id, row["span_id"], parent, service, int(failed), duration(record)))
                elif found["service_name"] != service:
                    _bump_edge(conn, ws, found["service_name"], service, failed, duration(record), trace_id, now)
            for child in conn.execute("SELECT * FROM intel_pending WHERE workspace_id=? AND trace_id=? AND parent_span_id=?",
                                      (ws, trace_id, row["span_id"])).fetchall():
                if child["child_service"] != service:
                    _bump_edge(conn, ws, service, child["child_service"], bool(child["child_error"]), child["child_duration_ns"], trace_id, now)
                conn.execute("DELETE FROM intel_pending WHERE workspace_id=? AND trace_id=? AND child_span_id=?",
                             (ws, trace_id, child["child_span_id"]))
        conn.execute("INSERT INTO intel_checkpoint(workspace_id,trace_id,projected_seq) VALUES (?,?,?) "
                     "ON CONFLICT(workspace_id,trace_id) DO UPDATE SET projected_seq=excluded.projected_seq "
                     "WHERE intel_checkpoint.projected_seq<excluded.projected_seq", (ws, trace_id, to_seq))
    return len(rows)


def status(conn, workspace_id):
    """How far behind the model is, without doing any projection work (cheap enough for every read)."""
    remaining = conn.execute(
        "SELECT COUNT(*) FROM telemetry_traces t LEFT JOIN intel_checkpoint c ON c.workspace_id=t.workspace_id AND c.trace_id=t.trace_id "
        "WHERE t.workspace_id=? AND t.ingest_seq>COALESCE(c.projected_seq,0)", (workspace_id,)).fetchone()[0]
    return {"projected_spans": 0, "projected_traces": 0, "traces_remaining": remaining, "complete": remaining == 0}


def project(conn, workspace_id, *, max_spans=50_000, max_traces=500):
    """Project pending spans; returns how much was done and how much remains (never silently partial)."""
    dirty = conn.execute(
        "SELECT t.trace_id, t.ingest_seq, COALESCE(c.projected_seq,0) AS done FROM telemetry_traces t "
        "LEFT JOIN intel_checkpoint c ON c.workspace_id=t.workspace_id AND c.trace_id=t.trace_id "
        "WHERE t.workspace_id=? AND t.ingest_seq>COALESCE(c.projected_seq,0) ORDER BY t.updated_at, t.trace_id LIMIT ?",
        (workspace_id, max_traces + 1)).fetchall()
    more_traces = len(dirty) > max_traces
    spans = traces = 0
    now = now_iso()
    for row in dirty[:max_traces]:
        if spans >= max_spans:
            more_traces = True
            break
        upto = min(row["ingest_seq"], row["done"] + (max_spans - spans))
        spans += _project_trace(conn, workspace_id, row["trace_id"], row["done"], upto, now)
        traces += 1
    remaining = conn.execute(
        "SELECT COUNT(*) FROM telemetry_traces t LEFT JOIN intel_checkpoint c ON c.workspace_id=t.workspace_id AND c.trace_id=t.trace_id "
        "WHERE t.workspace_id=? AND t.ingest_seq>COALESCE(c.projected_seq,0)", (workspace_id,)).fetchone()[0]
    return {"projected_spans": spans, "projected_traces": traces, "traces_remaining": remaining,
            "complete": remaining == 0 and not more_traces}
