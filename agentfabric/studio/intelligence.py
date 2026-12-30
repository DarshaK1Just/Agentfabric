"""Evidence-backed investigation, change impact, outcome assurance and optimization over native observations.

Principles (enforced by what the functions can and cannot return):
  * Deterministic rules over stored evidence. No model is called; nothing here can invent a cause.
  * Every finding lists the spans/facts it rests on, the alternatives it did not rule out, and what to do next.
  * "Observed" (telemetry), "intact" (evidence integrity) and "verified" (independent read-back) stay separate words.
  * Predicted impact (graph reachability) is never presented as established impact (measured before/after).
  * Optimization output is a recommendation with assumptions; nothing is applied and nothing is replayed automatically.
"""
import json
import math

from . import telemetry
from .intel_projection import MODEL_KEYS, attribute, duration, number, project

MAX_TRACE_SPANS = 5000
CATEGORY_ORDER = ("configuration_or_credential", "policy_or_authorization", "client_cancellation", "schema_or_config_change",
                  "infrastructure_or_resource", "model_failure", "tool_or_provider_failure", "infrastructure_bottleneck",
                  "partial_or_inconsistent_outcome", "missing_or_contradictory_telemetry", "recent_change", "unclassified_service_error")
CLOCK_TOLERANCE_NS = 5_000_000  # a child may start/end this far outside its parent before we call the timestamps contradictory


def status_code(record):
    attrs = record.get("attributes") or {}
    for key in ("http.response.status_code", "http.status_code"):
        if attrs.get(key) not in (None, ""):
            return number(attrs[key])
    return None


def error_type(record):
    for event in record.get("events") or []:
        if event.get("name") == "exception":
            attrs = event.get("attributes") or {}
            return str(attrs.get("exception.type") or ""), str(attrs.get("exception.message") or "")
    attrs = record.get("attributes") or {}
    return str(attrs.get("error.type") or ""), str(record.get("status_message") or "")


def is_error(record):
    code = status_code(record)
    return telemetry._failure(record) is not None or (code is not None and code >= 400)


def load_trace(conn, ws, trace_id, limit=None):
    limit = limit or MAX_TRACE_SPANS
    rows = conn.execute("SELECT record_json FROM telemetry_spans WHERE workspace_id=? AND trace_id=? ORDER BY ingest_seq LIMIT ?",
                        (ws, trace_id, limit + 1)).fetchall()
    records = [json.loads(r["record_json"]) for r in rows[:limit]]
    return records, len(rows) > limit


def _fact(record, text):
    return {"span_id": record["span_id"], "service": record["service_name"], "span": record["name"], "fact": text}


# --------------------------------------------------------------------------- relationship model
def graph(conn, ws):
    entities = conn.execute("SELECT * FROM intel_entities WHERE workspace_id=? ORDER BY kind,name", (ws,)).fetchall()
    edges = conn.execute("SELECT * FROM intel_edges WHERE workspace_id=? ORDER BY calls DESC, src, dst", (ws,)).fetchall()
    versions = conn.execute("SELECT * FROM intel_service_versions WHERE workspace_id=? ORDER BY service, first_seen_ns", (ws,)).fetchall()
    return {"entities": [{"kind": e["kind"], "name": e["name"], "spans": e["spans"], "errors": e["errors"],
                          "avg_duration_ms": round(e["duration_ns_total"] / max(e["spans"], 1) / 1e6, 3),
                          "input_tokens": e["input_tokens"], "output_tokens": e["output_tokens"],
                          "first_seen": e["first_seen"], "last_seen": e["last_seen"]} for e in entities],
            "edges": [{"from": e["src"], "to": e["dst"], "relation": "calls", "calls": e["calls"], "errors": e["errors"],
                       "avg_duration_ms": round(e["duration_ns_total"] / max(e["calls"], 1) / 1e6, 3),
                       "evidence": "observed_parent_child_spans", "sample_trace_id": e["sample_trace_id"]} for e in edges],
            "service_versions": [{"service": v["service"], "version": v["version"], "spans": v["spans"], "errors": v["errors"],
                                  "first_seen": v["first_seen"]} for v in versions],
            "note": "Derived from observed spans only. Edges are service-to-service calls seen in traces, not declared architecture."}


# --------------------------------------------------------------------------- investigation / diagnosis
def _baseline_queue(conn, ws, exclude_trace):
    rows = conn.execute("SELECT record_json FROM telemetry_spans WHERE workspace_id=? AND trace_id<>? ORDER BY received_at DESC, trace_id DESC LIMIT 2000",
                        (ws, exclude_trace)).fetchall()
    values = []
    for row in rows:
        record = json.loads(row["record_json"])
        if record.get("parent_span_id") is None and (record.get("attributes") or {}).get("queue.wait_ms") not in (None, ""):
            values.append(number(record["attributes"]["queue.wait_ms"]))
    values.sort()
    return values


def _classify(origin):
    et, message = error_type(origin)
    code, text = status_code(origin), f"{et} {message}".lower()
    has_model = attribute(origin, MODEL_KEYS) is not None
    def rule(category, label, strength, steps, alternatives):
        return {"category": category, "label": label, "strength": strength, "next_steps": steps, "alternatives": alternatives}
    if code == 401 or any(k in text for k in ("credential", "unauthor", "token expired", "auth")):
        return rule("configuration_or_credential", "credential rejected or expired", 0.9,
                    ["Check the credential's validity window and scopes", "Rotate the credential and re-check the connector"],
                    ["policy_or_authorization", "tool_or_provider_failure"])
    if code == 403 or any(k in text for k in ("policy", "denied", "forbidden", "permission")):
        return rule("policy_or_authorization", "request refused by policy or authorization", 0.9,
                    ["Review the policy decision recorded for this request", "Confirm the caller has the required scope"],
                    ["configuration_or_credential"])
    if code == 499 or "cancel" in text:
        return rule("client_cancellation", "request cancelled by the caller", 0.85,
                    ["Check client timeouts and user-initiated aborts for this operation"], ["infrastructure_bottleneck"])
    if any(k in text for k in ("schema", "validation", "mismatch", "drift", "incompatible")):
        return rule("schema_or_config_change", "payload or version incompatibility", 0.8,
                    ["Compare the producer and consumer schema/version for this call", "Check for a recent deploy of either service"],
                    ["recent_change", "tool_or_provider_failure"])
    if code == 429 or "ratelimit" in text.replace(" ", "") or "throttl" in text or "quota" in text:
        return rule("model_failure" if has_model else "tool_or_provider_failure", "rate limited by the callee", 0.85,
                    ["Check quota and request rate for this provider", "Review the retry/backoff settings of the caller"],
                    ["infrastructure_bottleneck"])
    if any(k in text for k in ("resource", "oom", "memory", "pressure", "exhaust")):
        return rule("infrastructure_or_resource", "resource exhaustion reported", 0.8,
                    ["Inspect CPU, memory and connection-pool metrics for this service at the span time"], ["infrastructure_bottleneck"])
    if "reset" in text or "connection" in text or "network" in text:
        return rule("infrastructure_or_resource", "connection-level failure", 0.75,
                    ["Check network path, load balancer and the callee's availability at the span time"], ["tool_or_provider_failure"])
    if "stream" in text and has_model:
        return rule("model_failure", "model response interrupted", 0.75, ["Check provider status and streaming timeouts for this model"],
                    ["infrastructure_or_resource"])
    if code in (500, 502, 503, 504) or any(k in text for k in ("timeout", "unavailable", "dependency", "upstream", "storage")):
        return rule("model_failure" if has_model else "tool_or_provider_failure", "callee failed or timed out", 0.7,
                    ["Check the callee's health around the span time", "Compare this callee's error rate across other traces"],
                    ["infrastructure_or_resource", "recent_change"])
    return rule("unclassified_service_error", "error without a recognizable signature", 0.3,
                ["Inspect the span's attributes and events"], list(CATEGORY_ORDER[:-1]))


def investigate(conn, ws, trace_id):
    spans, truncated = load_trace(conn, ws, trace_id)
    if not spans:
        return None
    by_id = {s["span_id"]: s for s in spans}
    children = {}
    for s in spans:
        children.setdefault(s.get("parent_span_id"), []).append(s)
    roots = [s for s in spans if s.get("parent_span_id") is None]
    missing_parents = sorted({s["parent_span_id"] for s in spans if s.get("parent_span_id") and s["parent_span_id"] not in by_id})
    errors = [s for s in spans if is_error(s)]
    error_ids = {s["span_id"] for s in errors}
    origins = [s for s in errors if not any(c["span_id"] in error_ids for c in children.get(s["span_id"], []))]
    services = {}
    for s in spans:
        row = services.setdefault(s["service_name"], {"service": s["service_name"], "versions": set(), "spans": 0, "errors": 0, "duration_ms": 0.0})
        row["spans"] += 1
        row["errors"] += int(s["span_id"] in error_ids)
        row["duration_ms"] += duration(s) / 1e6
        if s.get("service_version"):
            row["versions"].add(s["service_version"])
    hypotheses, contradictions, missing = [], [], []

    for origin in origins:
        base = _classify(origin)
        et, message = error_type(origin)
        evidence = [_fact(origin, f"error observed (status {status_code(origin)}, type '{et or 'n/a'}', message '{message[:80]}')")]
        chain, parent = [], by_id.get(origin.get("parent_span_id"))
        while parent is not None and len(chain) < 16:
            if parent["span_id"] in error_ids:
                chain.append(parent)
            parent = by_id.get(parent.get("parent_span_id"))
        if chain:
            evidence.append({"span_id": chain[0]["span_id"], "service": chain[0]["service_name"], "span": chain[0]["name"],
                             "fact": f"{len(chain)} ancestor span(s) also report an error, consistent with the failure propagating upward"})
        hypotheses.append({**base, "origin_span_id": origin["span_id"], "origin_service": origin["service_name"], "evidence": evidence,
                           "strength": base["strength"] + (0.05 if chain else 0.0)})

    root_ok = [r for r in roots if not is_error(r)]
    if origins and root_ok:
        hypotheses.append({"category": "partial_or_inconsistent_outcome", "label": "root reports success while a descendant failed",
                           "strength": 0.7, "origin_span_id": origins[0]["span_id"], "origin_service": origins[0]["service_name"],
                           "evidence": [_fact(root_ok[0], "root span reports no error"), _fact(origins[0], "a descendant span reports an error")],
                           "alternatives": ["tool_or_provider_failure", "model_failure"],
                           "next_steps": ["Verify the business outcome independently before treating the request as successful"]})
        contradictions.append({"kind": "masked_failure", "detail": "The root span reports success although a descendant span failed."})

    if missing_parents or not roots:
        detail = f"{len(missing_parents)} parent span(s) never observed" if missing_parents else "no root span observed"
        missing.append({"kind": "missing_spans", "detail": detail, "span_ids": missing_parents[:20]})
        hypotheses.append({"category": "missing_or_contradictory_telemetry", "label": "trace is incomplete", "strength": 0.8,
                           "origin_span_id": None, "origin_service": None, "evidence": [{"span_id": None, "service": None, "span": None, "fact": detail}],
                           "alternatives": ["tool_or_provider_failure"],
                           "next_steps": ["Check that every service in the call path exports to this workspace", "Re-check after late exports arrive"]})
    skewed = [s for s in spans if by_id.get(s.get("parent_span_id")) is not None and (
        number(s["start_ns"]) < number(by_id[s["parent_span_id"]]["start_ns"]) - CLOCK_TOLERANCE_NS
        or number(s["end_ns"]) > number(by_id[s["parent_span_id"]]["end_ns"]) + CLOCK_TOLERANCE_NS)]
    if skewed:
        contradictions.append({"kind": "child_outside_parent_window", "detail": f"{len(skewed)} span(s) start or end outside their parent's window",
                               "span_ids": [s["span_id"] for s in skewed[:20]]})
        hypotheses.append({"category": "missing_or_contradictory_telemetry", "label": "timestamps contradict the parent/child structure",
                           "strength": 0.55, "origin_span_id": skewed[0]["span_id"], "origin_service": skewed[0]["service_name"],
                           "evidence": [_fact(skewed[0], "span lies outside its parent's time window")],
                           "alternatives": ["infrastructure_bottleneck"],
                           "next_steps": ["Compare clocks (NTP) across the services involved", "Treat latency numbers for these spans as unreliable"]})

    for root in roots[:1]:
        wait = (root.get("attributes") or {}).get("queue.wait_ms")
        if wait not in (None, ""):
            baseline = _baseline_queue(conn, ws, trace_id)
            if len(baseline) >= 30:
                # Median and MAD, not a percentile: the anomalies being sought must not inflate their own threshold.
                median = baseline[len(baseline) // 2]
                mad = sorted(abs(v - median) for v in baseline)[len(baseline) // 2]
                limit = median + 8 * max(mad * 1.4826, 10.0)
                if number(wait) > max(limit, 50):
                    hypotheses.append({"category": "infrastructure_bottleneck", "label": "request waited unusually long before processing",
                                       "strength": 0.6, "origin_span_id": root["span_id"], "origin_service": root["service_name"],
                                       "evidence": [_fact(root, f"queue.wait_ms={number(wait)} against a workspace median of {median} (robust limit {round(limit)}) over {len(baseline)} recent requests")],
                                       "alternatives": ["infrastructure_or_resource", "recent_change"],
                                       "next_steps": ["Check queue depth and worker capacity at the request time"]})

    for origin in origins:
        svc = origin["service_name"]
        version = origin.get("service_version")
        if version:
            versions = conn.execute("SELECT version,first_seen_ns FROM intel_service_versions WHERE workspace_id=? AND service=? "
                                    "ORDER BY first_seen_ns", (ws, svc)).fetchall()
            if len(versions) > 1 and versions[-1]["version"] == version and number(origin["start_ns"]) - versions[-1]["first_seen_ns"] < 24 * 3600 * 10**9:
                hypotheses.append({"category": "recent_change", "label": "failing service version was introduced recently", "strength": 0.35,
                                   "origin_span_id": origin["span_id"], "origin_service": svc,
                                   "evidence": [_fact(origin, f"service {svc} version {version} first seen less than 24h before this span; previous version {versions[-2]['version']}")],
                                   "alternatives": ["tool_or_provider_failure"],
                                   "next_steps": ["Compare error rates between the versions (see change impact)"]})
    hypotheses.sort(key=lambda h: (-h["strength"], CATEGORY_ORDER.index(h["category"])))
    for rank, h in enumerate(hypotheses[:8], 1):
        h["rank"] = rank
        h["confidence"] = "high" if h["strength"] >= 0.8 else "medium" if h["strength"] >= 0.55 else "low"
        h["basis"] = "rule-based evidence strength, not a calibrated probability"

    if errors:
        verdict = "failure_observed"
    elif missing_parents or not roots:
        verdict = "incomplete_telemetry"
    else:
        verdict = "no_failure_observed"
    uncertainty = ["Telemetry shows what services reported; it does not establish the business outcome."]
    if verdict == "no_failure_observed":
        uncertainty.append("No error was observed. A success claim here is unverified: false successes, partial commits and stale reads "
                           "produce healthy-looking telemetry and need an independent read-back (see assurance).")
    if truncated:
        uncertainty.append(f"Only the first {MAX_TRACE_SPANS} spans were analysed.")
    incidents = [r["id"] for r in conn.execute(
        "SELECT DISTINCT incident_id AS id FROM telemetry_incident_spans WHERE workspace_id=? AND trace_id=?", (ws, trace_id)).fetchall()]
    links = [r["external_id"] for r in conn.execute(
        "SELECT external_id FROM external_executions WHERE workspace_id=? AND external_id=?", (ws, f"otlp:{trace_id}")).fetchall()]
    return {"trace_id": trace_id, "evidence_class": "telemetry_observation", "verdict": verdict, "business_outcome": "unverified",
            "span_count": len(spans), "services": [{**v, "versions": sorted(v["versions"]), "duration_ms": round(v["duration_ms"], 3)} for v in services.values()],
            "error_origins": [{"span_id": o["span_id"], "service": o["service_name"], "span": o["name"]} for o in origins],
            "hypotheses": hypotheses[:8], "contradictions": contradictions, "missing_telemetry": missing, "uncertainty": uncertainty,
            "linked_telemetry_incidents": incidents, "linked_executions": links,
            "next_steps": (hypotheses[0]["next_steps"] if hypotheses else ["Verify the outcome independently if it matters"]),
            "cause": "not_established"}


# --------------------------------------------------------------------------- change impact
def _callers(conn, ws, service, depth=3):
    seen, frontier, layers = {service}, [service], []
    for level in range(depth):
        nxt = []
        for node in frontier:
            for edge in conn.execute("SELECT src,calls,errors FROM intel_edges WHERE workspace_id=? AND dst=?", (ws, node)).fetchall():
                if edge["src"] not in seen:
                    seen.add(edge["src"])
                    nxt.append(edge["src"])
                    layers.append({"service": edge["src"], "distance": level + 1, "via": node, "observed_calls": edge["calls"]})
        frontier = nxt
    return layers


def _sample_cases(conn, ws, service, limit_rows=3000, max_cases=8):
    rows = conn.execute("SELECT trace_id, record_json FROM telemetry_spans WHERE workspace_id=? AND record_json LIKE ? "
                        "ORDER BY received_at DESC, trace_id DESC LIMIT ?", (ws, f'%"service_name":"{service}"%', limit_rows)).fetchall()
    traces = []
    for row in rows:
        if row["trace_id"] not in traces:
            traces.append(row["trace_id"])
    shapes = {}
    for trace_id in traces[:400]:
        spans, _ = load_trace(conn, ws, trace_id, limit=300)
        shape = tuple(sorted({(s["service_name"], s["name"]) for s in spans}))
        failed = any(is_error(s) for s in spans)
        entry = shapes.setdefault(shape, {"count": 0, "pass": None, "fail": None})
        entry["count"] += 1
        key = "fail" if failed else "pass"
        if entry[key] is None:
            entry[key] = trace_id
    cases = []
    for shape, entry in sorted(shapes.items(), key=lambda kv: -kv[1]["count"])[:max_cases]:
        for outcome in ("fail", "pass"):
            if entry[outcome]:
                cases.append({"trace_id": entry[outcome], "observed_outcome": "failed" if outcome == "fail" else "no_error_observed",
                              "path": [f"{s}:{n}" for s, n in shape], "traces_with_this_path": entry["count"],
                              "reason": "one representative per distinct observed path through the changed service and per outcome",
                              "status": "recommended", "replayed": False})
    return cases, len(traces), len(shapes)


MIN_TRACES_PER_ARM = 30
CONCURRENT_WINDOW_NS = 3600 * 10**9
MIN_COVERAGE = 0.8  # share of each arm's traces that must fall in strata present in both arms


def _arm_rows(conn, ws, service, version, lo_ns=None, hi_ns=None):
    sql = "SELECT stratum, COUNT(*) AS n, SUM(failed) AS f FROM intel_version_traces WHERE workspace_id=? AND service=? AND version=?"
    args = [ws, service, version]
    if lo_ns is not None:
        sql, args = sql + " AND first_seen_ns>=? AND first_seen_ns<=?", args + [lo_ns, hi_ns]
    return {r["stratum"]: (r["n"], int(r["f"] or 0)) for r in conn.execute(sql + " GROUP BY stratum", args).fetchall()}


def _stratified(before, after):
    """Mantel-Haenszel risk difference (after minus before) over strata present in both arms, with its test statistic.

    Comparing like with like: a version that simply receives a different mix of operations is not worse because of the mix."""
    num = den = var_rd = var_cmh = excess = 0.0
    used = 0
    for stratum in set(before) & set(after):
        n0, f0 = before[stratum]
        n1, f1 = after[stratum]
        n = n0 + n1
        if n0 == 0 or n1 == 0 or n < 2:
            continue
        used += 1
        w = n1 * n0 / n
        p0, p1 = f0 / n0, f1 / n1
        num += w * (p1 - p0)
        den += w
        var_rd += w * w * (p1 * (1 - p1) / n1 + p0 * (1 - p0) / n0)
        failures, successes = f0 + f1, n - f0 - f1
        excess += f1 - n1 * failures / n
        var_cmh += n1 * n0 * failures * successes / (n * n * (n - 1))
    if not used or den == 0:
        return None
    rd = num / den
    se = math.sqrt(var_rd) / den if var_rd > 0 else 0.0
    z = excess / math.sqrt(var_cmh) if var_cmh > 0 else 0.0
    return {"risk_difference": rd, "ci95": [rd - 1.96 * se, rd + 1.96 * se], "z": z, "strata": used}


def change_impact(conn, ws, service=None):
    """Version changes, reported as three different things that must not be conflated:
      predicted_impact     graph reachability from observed calls; nothing is measured
      observed_impact      an *observational* comparison of trace failure rates between versions; a signal, never a causal finding
      experimental_impact  a controlled evaluation of the change; none is linked here, so it is always ``none_linked``
    The unit is the trace (spans of one trace are correlated, a propagating error would otherwise count many times); arms are
    stratified by the trace's root operation; when both versions served at the same time the comparison is restricted to that
    overlap; other services changing within the hour makes the signal confounded rather than a regression."""
    rows = conn.execute("SELECT * FROM intel_service_versions WHERE workspace_id=? ORDER BY service, first_seen_ns", (ws,)).fetchall()
    by_service = {}
    for row in rows:
        by_service.setdefault(row["service"], []).append(row)
    changes = []
    for svc, versions in sorted(by_service.items()):
        if service and svc != service or len(versions) < 2:
            continue
        for before, after in zip(versions, versions[1:]):
            overlap_lo, overlap_hi = after["first_seen_ns"], min(before["last_seen_ns"], after["last_seen_ns"])
            contemporaneous = before["last_seen_ns"] > after["first_seen_ns"]
            if contemporaneous:
                arm_before = _arm_rows(conn, ws, svc, before["version"], overlap_lo, overlap_hi)
                arm_after = _arm_rows(conn, ws, svc, after["version"], overlap_lo, overlap_hi)
            else:
                arm_before, arm_after = _arm_rows(conn, ws, svc, before["version"]), _arm_rows(conn, ws, svc, after["version"])
            n0, f0 = sum(v[0] for v in arm_before.values()), sum(v[1] for v in arm_before.values())
            n1, f1 = sum(v[0] for v in arm_after.values()), sum(v[1] for v in arm_after.values())
            shared = set(arm_before) & set(arm_after)
            cov0 = sum(arm_before[s][0] for s in shared) / n0 if n0 else 0.0
            cov1 = sum(arm_after[s][0] for s in shared) / n1 if n1 else 0.0
            concurrent = [{"service": other["service"], "from_version": None, "to_version": other["version"], "first_seen_ns": other["first_seen_ns"]}
                          for other in rows if other["service"] != svc and by_service[other["service"]][0]["version"] != other["version"]
                          and abs(other["first_seen_ns"] - after["first_seen_ns"]) <= CONCURRENT_WINDOW_NS]
            stat = _stratified(arm_before, arm_after) if min(n0, n1) else None
            if min(n0, n1) < MIN_TRACES_PER_ARM:
                status = "insufficient_evidence"
            elif stat is None or min(cov0, cov1) < MIN_COVERAGE:
                status = "workload_not_comparable"
            elif concurrent:
                status = "confounded_by_concurrent_changes"
            elif stat["z"] >= 2.58 and stat["risk_difference"] >= 0.02:
                status = "regression_signal"
            elif stat["z"] <= -2.58 and stat["risk_difference"] <= -0.02:
                status = "improvement_signal"
            else:
                status = "no_difference_detected"
            callers = _callers(conn, ws, svc)
            cases, traces_seen, paths = _sample_cases(conn, ws, svc)
            design = "contemporaneous_versions" if contemporaneous else "sequential_before_after"
            changes.append({
                "service": svc, "change": "service_version", "from_version": before["version"], "to_version": after["version"],
                "observed_at": after["first_seen"],
                "predicted_impact": {"basis": "graph reachability from observed calls; not measured",
                                     "callers": callers, "callees": [{"service": e["dst"], "observed_calls": e["calls"]} for e in conn.execute(
                                         "SELECT dst,calls FROM intel_edges WHERE workspace_id=? AND src=? ORDER BY calls DESC", (ws, svc)).fetchall()]},
                "observed_impact": {
                    "basis": ("observed trace failure rates compared within the period both versions served (contemporaneous), stratified by root operation"
                              if contemporaneous else "observed trace failure rates before vs after, stratified by root operation (sequential, time-confounded)"),
                    "unit": "trace", "design": design, "status": status, "causal_status": "not_established",
                    "before": {"traces": n0, "failing_traces": f0, "failure_rate": round(f0 / n0, 4) if n0 else None},
                    "after": {"traces": n1, "failing_traces": f1, "failure_rate": round(f1 / n1, 4) if n1 else None},
                    "strata_compared": stat["strata"] if stat else 0,
                    "coverage": {"before": round(cov0, 3), "after": round(cov1, 3), "required": MIN_COVERAGE},
                    "adjusted_risk_difference": round(stat["risk_difference"], 4) if stat else None,
                    "ci95": [round(x, 4) for x in stat["ci95"]] if stat else None, "z": round(stat["z"], 2) if stat else None,
                    "minimum_traces_per_version": MIN_TRACES_PER_ARM, "concurrent_changes": concurrent,
                    "caveat": ("Sequential comparison: time of day, traffic and any other change between the periods can explain a difference. "
                               if not contemporaneous else "") + "Observational data cannot establish that the change caused the difference."},
                "experimental_impact": {"status": "none_linked", "reason": "No controlled evaluation (paired regression run or release check) is linked to this change."},
                "regression_recommendation": {"cases": cases, "traces_examined": traces_seen, "distinct_paths": paths,
                                              "note": "Replay these representative cases, not every historical execution; none has been replayed."}})
    return {"changes": changes, "note": "Predicted, observed and experimental impact are separate and must not be conflated."}


# --------------------------------------------------------------------------- outcome assurance
def _dig(document, dotted):
    for part in dotted.split("."):
        if not isinstance(document, dict) or part not in document:
            return None
        document = document[part]
    return document


def trace_completeness(conn, ws, trace_id):
    """What the stored spans can and cannot say about completeness. Telemetry can show gaps; it can never prove there are none
    (a sampled or dropped span leaves no trace), so the strongest state is ``no_gaps_observed``, never ``complete``."""
    spans, truncated = load_trace(conn, ws, trace_id)
    by_id = {s["span_id"] for s in spans}
    roots = [s for s in spans if s.get("parent_span_id") is None]
    missing = sorted({s["parent_span_id"] for s in spans if s.get("parent_span_id") and s["parent_span_id"] not in by_id})
    reasons = []
    if truncated:
        reasons.append("analysis_truncated_at_span_limit")
    if not roots:
        reasons.append("no_root_span_observed")
    if missing:
        reasons.append("parent_spans_never_observed")
    return {"spans": spans, "roots": roots, "missing_parents": missing, "truncated": truncated,
            "state": "gaps_observed" if reasons else "no_gaps_observed", "reasons": reasons,
            "proven_complete": False}


def assurance(conn, ws, trace_id, *, binding_id=None):
    """Four separate statements about one trace: what the application reported, how complete and intact the evidence is, and what an
    authorized independent read-back found. The last exists only through an explicit verification binding whose connector authority
    is current and a recorded verification read; nothing here reads a provider."""
    from . import verification as vf
    comp = trace_completeness(conn, ws, trace_id)
    spans = comp["spans"]
    if not spans:
        return None
    errors = [s for s in spans if is_error(s)]
    if errors:
        claim, claim_reason = "failure_observed", "an error was observed in the stored spans"
    elif comp["reasons"]:
        claim, claim_reason = "indeterminate", "the stored spans have gaps (" + ", ".join(comp["reasons"]) + "), so a success cannot be asserted"
    else:
        claim, claim_reason = "success_claimed", "no error and no gaps were observed in the stored spans; this does not prove nothing is missing"
    integrity = telemetry.verify_trace(conn, ws, trace_id)
    out = {"trace_id": trace_id, "observed_application_outcome": claim, "observed_outcome_reason": claim_reason,
           "evidence_completeness": {"state": comp["state"], "reasons": comp["reasons"], "proven_complete": False,
                                     "spans_analysed": len(spans), "missing_parent_span_ids": comp["missing_parents"][:20]},
           "evidence_integrity": {"verified": bool(integrity and integrity["integrity_verified"]), "checked_spans": integrity["checked_spans"] if integrity else 0},
           "independent_outcome": "unverified", "binding_id": binding_id, "provider": None, "object": None, "identifier": None, "provider_field": None,
           "provider_value": None, "expected_value": None, "reason": None, "discrepancy": None, "repeat_guidance": "unknown", "authority_current": None,
           "verification_evidence_id": None, "verification_observed_at": None, "evidence_stale_for_trace": None, "bindings_available": [],
           "uncertainty": [], "read_only": True,
           "note": "Observed outcome, evidence completeness, evidence integrity and independently verified outcome are four different statements."}
    attr_values = lambda key: next((str((s.get("attributes") or {}).get(key)) for s in comp["roots"] + spans if (s.get("attributes") or {}).get(key) not in (None, "")), None)
    out["bindings_available"] = [b["id"] for b in vf.list_bindings(conn, ws) if b["valid"] and attr_values(b["id_attribute"]) is not None]
    if binding_id is None:
        out["reason"] = "binding_required"
        out["uncertainty"].append("No verification binding was named: an independent outcome needs an explicit, authorized binding.")
        return out
    row = vf.get_binding_row(conn, ws, binding_id)
    out.update(provider=row["connector_name"], object=row["object"], provider_field=row["field"], expected_value=row["expected"])
    problems = vf.binding_problems(conn, ws, row)
    out["authority_current"] = not problems
    if problems:
        out["reason"] = "binding_not_valid"
        out["uncertainty"].append("The binding's connector authority is not current: " + ", ".join(problems) + ". Verify it again before relying on it.")
        return out
    identifier = attr_values(row["id_attribute"])
    out["identifier"] = identifier
    if identifier is None:
        out["reason"] = "trace_has_no_identifier_for_the_binding_attribute"
        out["uncertainty"].append("The trace carries no value for the binding's identifier attribute.")
        return out
    evidence = vf.latest_evidence(conn, ws, trace_id, binding_id)
    if evidence is None or evidence["identifier"] != identifier:
        out["reason"] = "no_verification_performed"
        out["uncertainty"].append("No authorized verification read has been recorded for this trace. See the evidence-gap plan for the read that would resolve it.")
        return out
    connector = conn.execute("SELECT * FROM connector_instances WHERE id=? AND workspace_id=?", (row["connector_id"], ws)).fetchone()
    from . import connectors as cx
    out["verification_evidence_id"], out["verification_observed_at"] = evidence["id"], evidence["observed_at"]
    out["evidence_stale_for_trace"] = evidence["trace_watermark"] < (integrity or {}).get("watermark", evidence["trace_watermark"])
    if not evidence["integrity"]:
        out["reason"] = "verification_evidence_failed_integrity_check"
        return out
    if evidence["connector_fingerprint"] != cx.fingerprint(connector):
        out["authority_current"] = False
        out["reason"] = "authority_changed_since_read"
        out["uncertainty"].append("The connector's configuration changed after this read, so the read no longer counts as verification.")
        return out
    kind = evidence["classification"]
    if evidence["status"] == "unavailable" or kind is None:
        out["reason"] = evidence["reason"] or "provider_unavailable"
        out["uncertainty"].append("The last verification read could not obtain the provider's state: " + out["reason"] + ".")
        return out
    out["provider_value"] = evidence["state_value"]
    out["independent_outcome"] = {"success": "verified_success", "failure": "verified_failure", "unknown": "unconfirmed_at_provider",
                                  "other": "verified_other_state", "absent": "verified_absent",
                                  "different_object": "verified_different_object"}[kind]
    if claim == "success_claimed":
        out["discrepancy"] = {"failure": "claimed_success_contradicted_by_provider", "absent": "claimed_success_contradicted_by_provider",
                              "other": "claimed_success_differs_from_provider_state", "unknown": "claimed_success_unconfirmed_at_provider",
                              "different_object": "claimed_success_refers_to_a_different_object"}.get(kind)
    elif claim == "failure_observed":
        out["discrepancy"] = {"success": "failure_reported_but_effect_present", "unknown": "failure_reported_but_outcome_unconfirmed",
                              "other": "failure_reported_but_provider_state_differs"}.get(kind)
    out["repeat_guidance"] = ("provider_confirms_effect_absent" if kind == "absent"
                              else "do_not_repeat_until_resolved" if kind in ("success", "unknown", "other", "different_object") else "unknown")
    if kind == "different_object":
        out["uncertainty"].append("The object the agent named is not the one this trace acted on (" + evidence["reason"] + "), so its state proves nothing here.")
    elif kind in ("success", "failure", "other") and not (evidence["match"] or {}).get("checked"):
        out["uncertainty"].append("Only the object's state was compared. Add match_fields to the binding to show that it is the object this trace acted on.")
    if evidence["integrity_kind"] == "checksum_only":
        out["uncertainty"].append("This evidence has a checksum but no seal: it detects corruption, not deliberate changes. Set AGENTFABRIC_EVIDENCE_KEY to seal it.")
    if kind == "unknown":
        out["uncertainty"].append(evidence["reason"] + "." if (evidence["reason"] or "").startswith("cannot_compare") else"The provider cannot say whether the operation happened; repeating it could duplicate the effect.")
    if claim == "indeterminate":
        out["uncertainty"].append("The application outcome itself is indeterminate (incomplete evidence); the provider state is reported without a discrepancy verdict.")
    return out


# --------------------------------------------------------------------------- optimization
def optimization(conn, ws, sample_traces=200):
    entities = conn.execute("SELECT * FROM intel_entities WHERE workspace_id=? AND kind IN ('service','model') ORDER BY duration_ns_total DESC", (ws,)).fetchall()
    total = sum(e["duration_ns_total"] for e in entities if e["kind"] == "service") or 1
    recommendations = []
    for e in entities:
        if e["kind"] == "service" and e["spans"] >= 20:
            share = e["duration_ns_total"] / total
            if share >= 0.4:
                recommendations.append({"kind": "latency_concentration", "target": e["name"], "evidence": {"share_of_span_time": round(share, 3), "spans": e["spans"]},
                                        "recommendation": f"{e['name']} accounts for {share:.0%} of observed span time; profile it first.", "estimated_effect": None})
    models = [e for e in entities if e["kind"] == "model" and e["spans"] > 0]
    usage = [{"model": m["name"], "calls": m["spans"], "errors": m["errors"], "avg_ms": round(m["duration_ns_total"] / m["spans"] / 1e6, 1),
              "avg_input_tokens": round(m["input_tokens"] / m["spans"]), "avg_output_tokens": round(m["output_tokens"] / m["spans"])} for m in models]
    if len(usage) >= 2:
        usage.sort(key=lambda u: u["avg_ms"])
        recommendations.append({"kind": "model_comparison", "target": [u["model"] for u in usage], "evidence": usage,
                                "recommendation": "Models differ in latency and token use on this workload. Evaluate a cheaper/faster candidate against the same quality and "
                                                  "outcome checks before routing any traffic; token counts are not cost (no price table is configured).",
                                "estimated_effect": None})
    rows = conn.execute("SELECT DISTINCT trace_id FROM telemetry_spans WHERE workspace_id=? ORDER BY trace_id DESC LIMIT ?", (ws, sample_traces)).fetchall()
    sequential, retries = [], []
    for row in rows:
        spans, _ = load_trace(conn, ws, row["trace_id"], limit=400)
        kids = {}
        for s in spans:
            kids.setdefault(s.get("parent_span_id"), []).append(s)
        for parent in spans:
            group = sorted(kids.get(parent["span_id"], []), key=lambda s: number(s["start_ns"]))
            if len(group) >= 2:
                services = {g["service_name"] for g in group}
                ordered = all(number(group[i + 1]["start_ns"]) >= number(group[i]["end_ns"]) - CLOCK_TOLERANCE_NS for i in range(len(group) - 1))
                if ordered and len(services) >= 2:
                    saving = sum(duration(g) for g in group) - max(duration(g) for g in group)
                    if parent and saving >= 0.2 * max(duration(parent), 1):
                        sequential.append((row["trace_id"], parent, group, saving))
            names = {}
            for g in group:
                names.setdefault((g["service_name"], g["name"]), []).append(g)
            for key, same in names.items():
                if len(same) >= 3 and any(is_error(g) for g in same):
                    retries.append((row["trace_id"], parent, key, len(same)))
    if sequential:
        best = max(sequential, key=lambda x: x[3])
        recommendations.append({"kind": "parallelization_candidate", "target": best[1]["name"],
                                "evidence": {"traces_matching": len({t for t, *_ in sequential}), "example_trace_id": best[0],
                                             "sequential_children": [f"{g['service_name']}:{g['name']}" for g in best[2]]},
                                "recommendation": "Child calls to different services ran strictly one after another. If they are independent, running them concurrently "
                                                  "could shorten the parent.",
                                "estimated_effect": {"upper_bound_ms_saved": round(best[3] / 1e6, 1),
                                                     "assumptions": ["children are independent", "no shared rate limit", "callee capacity allows concurrency"]}})
    if retries:
        best = max(retries, key=lambda x: x[3])
        recommendations.append({"kind": "retry_pattern", "target": f"{best[2][0]}:{best[2][1]}",
                                "evidence": {"traces_matching": len({t for t, *_ in retries}), "example_trace_id": best[0], "attempts_in_example": best[3]},
                                "recommendation": "The same call was repeated three or more times with at least one error. Check whether retries are bounded, backed off and safe "
                                                  "(idempotent) for this operation.", "estimated_effect": None})
    for r in recommendations:
        r["auto_apply"] = False
        r["before_adoption"] = ("Evaluate in a controlled environment against equivalent quality, outcome-correctness and safety requirements; "
                                "AgentFabric does not change production behaviour.")
    return {"recommendations": recommendations, "traces_sampled": len(rows),
            "note": "Recommendations are derived from observed spans and carry assumptions; none has been tested."}
