"""Incidents derived from observed failures: fingerprints, classification, causal timelines, hypotheses.

Everything here is *derived* from stored, hash-chained events. Classification and hypotheses are
rule-based heuristics and are labelled as such; an observed fact is never mixed with a hypothesis, and a
reproduction can confirm that a failure *condition* recurs in isolation, but nothing here claims a confirmed
root cause. What cannot be known (the expected outcome without a verification contract) is reported as a
missing prerequisite, never invented.
"""

import hashlib
import json
import re

from .db import tx
from .util import new_id, now_iso

# Tools whose name suggests they change something outside the agent. A heuristic, shown and editable by the user.
SIDE_EFFECT = re.compile(r"refund|charge|payment|transfer|delete|remove|update|write|send|create|cancel|submit|book", re.I)
RULES = (
    ("authorization", re.compile(r"permission|forbidden|unauthori[sz]ed|access denied|not allowed|\b40[13]\b|scope|credential", re.I)),
    ("infrastructure", re.compile(r"timeout|timed out|connection (refused|reset|aborted)|unavailable|\b50[234]\b|rate limit|"
                                  r"too many requests|\b429\b|dns|temporar", re.I)),
    ("model", re.compile(r"context length|content filter|refus|token limit|max tokens|hallucinat|safety", re.I)),
    ("data", re.compile(r"not found|missing|invalid|validation|schema|malformed|parse|decode|\b404\b|keyerror|lookuperror|"
                        r"valueerror|does not exist", re.I)),
)
_HEX = re.compile(r"\b[0-9a-f]{8,}\b", re.I)
_TOKEN_WITH_DIGIT = re.compile(r"\b[\w-]*\d[\w-]*\b")
_QUOTED = re.compile(r"""(['"]).*?\1""")


def normalize_message(message):
    """Variable parts (ids, numbers, quoted values) collapse to one placeholder so equivalent failures group together."""
    text = _QUOTED.sub("<v>", str(message or "").lower())
    text = _HEX.sub("<v>", text)
    text = _TOKEN_WITH_DIGIT.sub("<v>", text)
    return re.sub(r"\s+", " ", text).strip()[:200]


def fingerprint(agent, tool, error_type, pattern):
    return hashlib.sha256(f"{agent}|{tool or '-'}|{error_type}|{pattern}".encode()).hexdigest()[:16]


def load_events(conn, execution_id):
    rows = conn.execute("SELECT seq,event_id,kind,payload_json,occurred_at FROM external_events WHERE execution_id=? "
                        "ORDER BY seq", (execution_id,)).fetchall()
    return [{"seq": r["seq"], "event_id": r["event_id"], "kind": r["kind"], "payload": json.loads(r["payload_json"]),
             "occurred_at": r["occurred_at"]} for r in rows]


def _tool_of(event, events):
    payload = event["payload"]
    span = str(payload.get("span", ""))
    if span.startswith("execute_tool"):
        return span[len("execute_tool"):].strip() or None
    if payload.get("span_kind") == "tool":
        return span or None
    for prior in reversed([e for e in events if e["seq"] < event["seq"]]):
        if prior["kind"] == "tool_call" and prior["payload"].get("tool"):
            return str(prior["payload"]["tool"])
    return None


def verification_failure(conn, execution):
    """A failure the AGENT never reported: a mandatory contract assertion failed against independent provider evidence.

    Only intact version-2 evaluations count, so a tampered or legacy evaluation cannot raise (or hide) an incident.
    Returns ``{"type", "message", "tool", "evaluation_id"}`` or None."""
    import json as _json
    from .contract_service import evaluation_intact  # imported late: contract_service imports this module
    rows = conn.execute("SELECT * FROM contract_evaluations WHERE execution_id=? AND workspace_id=? AND verdict='fail' "
                        "ORDER BY created_at DESC, id DESC", (execution["id"], execution["workspace_id"])).fetchall()
    for row in rows:
        if not evaluation_intact(row):
            continue
        result = _json.loads(row["result_json"])
        failing = sorted(a["id"] for a in result["assertions"] if a["status"] == "fail" and a["mandatory"])
        if not failing:
            continue
        contract = conn.execute("SELECT name, spec_json FROM contracts WHERE id=?", (row["contract_id"],)).fetchone()
        tools = {a["id"]: a.get("tool") for a in _json.loads(contract["spec_json"])["assertions"]} if contract else {}
        tool = next((tools[f] for f in failing if tools.get(f)), None)
        name = contract["name"] if contract else result["contract"]["name"]
        return {"type": "VerificationFailure", "message": f"contract {name}: {', '.join(failing)} failed independent verification",
                "tool": tool, "evaluation_id": row["id"]}
    return None


def failure_point(events, verification=None):
    """The earliest reported error (by time, then arrival), the reported failure of the execution, or - when the agent
    reported nothing wrong - a failure established by independent verification."""
    errors = sorted((e for e in events if e["kind"] == "error"), key=lambda e: (e["occurred_at"], e["seq"]))
    if errors:
        event = errors[0]
        return {"event": event, "type": str(event["payload"].get("type") or "Error")[:120],
                "message": str(event["payload"].get("message") or "")[:500], "tool": _tool_of(event, events)}
    finished = next((e for e in events if e["kind"] == "execution_finished" and e["payload"].get("status") == "failed"), None)
    if finished:
        reason = str(finished["payload"].get("reason") or "execution reported failure")
        return {"event": finished, "type": "ReportedFailure", "message": reason[:500], "tool": None}
    if verification is not None and events:
        anchor = next((e for e in reversed(events) if e["kind"] == "execution_finished"), events[-1])
        return {"event": anchor, "type": "VerificationFailure", "message": verification["message"][:500],
                "tool": verification["tool"], "evaluation_id": verification["evaluation_id"]}
    return None


def classify(point, events):
    if point["type"] == "VerificationFailure":
        return "verification", {"rule": "independent_verification_failed", "matched": None, "heuristic": False,
                                "evaluation_id": point.get("evaluation_id")}
    text = f"{point['type']} {point['message']}"
    for label, pattern in RULES:
        match = pattern.search(text)
        if match:
            return label, {"rule": label, "matched": match.group(0), "heuristic": True}
    if point["event"]["payload"].get("span_kind") == "llm":
        return "model", {"rule": "llm_span_error", "matched": None, "heuristic": True}
    if point["tool"]:
        return "tool", {"rule": "error_raised_in_tool_without_a_more_specific_signal", "matched": None, "heuristic": True}
    return "unknown", {"rule": "no_signal", "matched": None, "heuristic": True}


def severity_for(label, tool):
    if tool and SIDE_EFFECT.search(tool):
        return "Critical" if label == "authorization" else "High"
    return "Medium"


def signature(conn, execution):
    events = load_events(conn, execution["id"])
    point = failure_point(events, verification_failure(conn, execution))
    if point is None:
        return None
    pattern = normalize_message(point["message"])
    label, basis = classify(point, events)
    basis["evidence"] = [{"execution_id": execution["id"], "seq": point["event"]["seq"]}]
    return {"fingerprint": fingerprint(execution["agent"], point["tool"], point["type"], pattern),
            "agent": execution["agent"], "tool": point["tool"], "error_type": point["type"], "pattern": pattern,
            "classification": label, "basis": basis, "severity": severity_for(label, point["tool"]),
            "message": point["message"]}


def sync(conn, workspace_id):
    """Idempotently upsert incidents from failed observed executions. User edits (status, owner, severity) are kept;
    a resolved incident that occurs again is reopened because that is a regression, not a new problem."""
    rows = conn.execute("SELECT * FROM external_executions WHERE workspace_id=? AND (status='failed' OR id IN ("
                        "SELECT execution_id FROM contract_evaluations WHERE workspace_id=? AND verdict='fail')) ORDER BY started_at",
                        (workspace_id, workspace_id)).fetchall()
    known = {r["execution_id"] for r in conn.execute(
        "SELECT ie.execution_id FROM incident_executions ie JOIN incidents i ON i.id=ie.incident_id WHERE i.workspace_id=?",
        (workspace_id,))}
    pending = [r for r in rows if r["id"] not in known]
    if not pending:
        return
    with tx(conn):
        for execution in pending:
            sig = signature(conn, execution)
            if sig is None:
                continue
            incident = conn.execute("SELECT * FROM incidents WHERE workspace_id=? AND fingerprint=?",
                                    (workspace_id, sig["fingerprint"])).fetchone()
            stamp = now_iso()
            if incident is None:
                incident_id = new_id("inc")
                title = f"{sig['error_type']} in {sig['tool'] or execution['agent']}: {sig['message'][:80]}"
                conn.execute(
                    "INSERT INTO incidents(id,workspace_id,fingerprint,title,classification,classification_basis_json,severity,"
                    "status,owner,agent,tool,error_type,error_pattern,occurrence_count,first_seen,last_seen,"
                    "representative_execution_id,created_at,updated_at) VALUES (?,?,?,?,?,?,?,'open',NULL,?,?,?,?,1,?,?,?,?,?)",
                    (incident_id, workspace_id, sig["fingerprint"], title, sig["classification"], json.dumps(sig["basis"]),
                     sig["severity"], sig["agent"], sig["tool"], sig["error_type"], sig["pattern"], execution["started_at"],
                     execution["updated_at"], execution["id"], stamp, stamp))
            else:
                incident_id = incident["id"]
                reopened = "'open'" if incident["status"] == "resolved" else "status"
                conn.execute(
                    f"UPDATE incidents SET occurrence_count=occurrence_count+1, status={reopened}, updated_at=?, "
                    "last_seen=CASE WHEN ?>last_seen THEN ? ELSE last_seen END, "
                    "first_seen=CASE WHEN ?<first_seen THEN ? ELSE first_seen END WHERE id=?",
                    (stamp, execution["updated_at"], execution["updated_at"], execution["started_at"],
                     execution["started_at"], incident_id))
            conn.execute("INSERT OR IGNORE INTO incident_executions(incident_id,execution_id) VALUES (?,?)",
                         (incident_id, execution["id"]))


# ---------------------------------------------------------------- derived detail
_TITLES = {"execution_started": "Execution started", "execution_finished": "Execution finished"}


def _title(event):
    kind, payload = event["kind"], event["payload"]
    tool = payload.get("tool") or str(payload.get("span", "")).replace("execute_tool", "").strip()
    if kind == "tool_call":
        return f"Called {tool or payload.get('span') or 'a tool'}"
    if kind == "tool_result":
        return f"{tool or payload.get('span') or 'Tool'} returned" + (" (error)" if payload.get("status") == "error" else "")
    if kind == "error":
        return f"Error: {payload.get('type', 'Error')}"
    if kind == "execution_finished":
        return f"Execution finished: {payload.get('status', '?')}"
    return _TITLES.get(kind, kind)


def causal_timeline(events, point):
    """Events in time order, marked context / cause_path / failure / after. Roles describe position, not proven causation."""
    ordered = sorted(events, key=lambda e: (e["occurred_at"], e["seq"]))
    failing = point["event"]
    ancestry, by_span = set(), {}
    for event in ordered:
        span_id = event["payload"].get("span_id")
        if span_id:
            by_span.setdefault(span_id, event["payload"].get("parent_span_id"))
    cursor = failing["payload"].get("span_id")
    while cursor:
        ancestry.add(cursor)
        cursor = by_span.get(cursor)
    items, passed = [], False
    last_pair = None
    if not ancestry:  # SDK-style traces: the calls immediately before the error
        before = [e for e in ordered if (e["occurred_at"], e["seq"]) < (failing["occurred_at"], failing["seq"])]
        last_pair = {e["seq"] for e in before[-2:] if e["kind"] in ("tool_call", "tool_result")}
    for event in ordered:
        if event["seq"] == failing["seq"]:
            role, passed = "failure", True
        elif passed:
            role = "after"
        elif event["payload"].get("span_id") in ancestry or (last_pair and event["seq"] in last_pair):
            role = "cause_path"
        else:
            role = "context"
        items.append({"seq": event["seq"], "kind": event["kind"], "occurred_at": event["occurred_at"],
                      "title": _title(event), "role": role, "late": event["payload"].get("late") is True,
                      "detail": json.dumps({k: v for k, v in event["payload"].items()
                                            if k in ("args", "result", "type", "message", "status", "duration_ms")},
                                           sort_keys=True)[:400]})
    return items


def hypotheses(conn, incident, point, events, execution):
    """Observed facts and hypotheses, kept strictly apart. Nothing here is a confirmed cause."""
    tool, label = incident["tool"], incident["classification"]
    ref = [{"execution_id": execution["id"], "seq": point["event"]["seq"]}]
    out = []
    if tool:
        out.append({"id": "obs-origin", "kind": "observed", "confidence": None, "status": "observed",
                    "statement": f"The error {point['type']} was reported while executing tool {tool}.", "evidence": ref})
    if tool:
        ok = conn.execute(
            "SELECT COUNT(DISTINCT x.id) FROM external_executions x JOIN external_events e ON e.execution_id=x.id "
            "WHERE x.workspace_id=? AND x.agent=? AND x.status='succeeded' AND e.kind='tool_call' AND "
            "(json_extract(e.payload_json,'$.tool')=? OR json_extract(e.payload_json,'$.span')=?)",
            (incident["workspace_id"], incident["agent"], tool, f"execute_tool {tool}")).fetchone()[0]
        if ok:
            out.append({"id": "obs-other-successes", "kind": "observed", "confidence": None, "status": "observed",
                        "statement": f"{ok} other execution(s) of this agent called {tool} and succeeded, so the tool is not failing every time.",
                        "evidence": []})
    text = {
        "authorization": f"The agent's credentials or scope may not permit {tool or 'this action'}; check the permissions granted to it.",
        "infrastructure": f"A dependency of {tool or 'the agent'} may have been slow or unavailable. Check whether the same call succeeds on retry.",
        "model": "The model's output may have been rejected (limit, filter or format). Inspect the model call that preceded the error.",
        "data": f"The input {tool or 'the agent'} received may reference a missing record or be malformed. Compare the recorded arguments with the source system.",
        "tool": f"{tool or 'The tool'} may have rejected the request because of a business rule or precondition. Inspect the recorded inputs before the call.",
        "verification": "The agent reported success, but the provider's own record contradicts it. Compare what the agent claimed with the "
                        "provider's record and with the tool's recorded response: the cause is not known yet.",
        "unknown": "There is not enough information to propose a cause. Add tool-call details to the telemetry.",
    }[label]
    out.append({"id": f"hyp-{label}", "kind": "hypothesis", "confidence": "low", "status": "unconfirmed",
                "statement": text, "evidence": ref,
                "basis": "independent verification failure (observed); the cause is a hypothesis" if label == "verification"
                else "rule-based classification (heuristic)"})
    return out


def capability_matrix(chain_ok, fixtures, harness_present, runner):
    """Four distinct capabilities, each with what is missing. Never implies replay or control of an observed agent."""
    ok_runner, runner_reason = runner
    missing = []
    if not fixtures["has_responses"]:
        missing.append("Recorded tool responses: the agent did not report tool results or arguments, so there is nothing to substitute.")
    if not harness_present:
        missing.append("A registered reproduction harness: code that re-runs your agent logic against recorded responses.")
    if not ok_runner:
        missing.append("Isolated runner: " + runner_reason)
    return {
        "observation": {"state": "available", "detail": "Reported events are stored and hash-chained."},
        "replay": {"state": "available" if chain_ok else "unavailable",
                   "detail": "Reconstructs the recorded history read-only. No tool is called again."
                   if chain_ok else "The stored event chain failed verification."},
        "reproduction": {"state": "available" if not missing else "missing_prerequisites", "missing": missing,
                         "detail": "Runs your harness in an isolated container against recorded responses."},
        "governance": {"state": "unavailable",
                       "detail": "Observed agents are not mediated by AgentFabric, so it cannot block or authorize their actions."},
    }


def build_fixtures(events, execution):
    """Recorded tool responses from the failing execution, for substitution inside the sandbox."""
    by_span, ordered, pending = {}, [], {}
    for event in sorted(events, key=lambda e: e["seq"]):
        payload, kind = event["payload"], event["kind"]
        attrs = payload.get("attributes") if isinstance(payload.get("attributes"), dict) else {}
        span_id = payload.get("span_id")
        if kind == "tool_call":
            tool = payload.get("tool") or (str(payload.get("span", "")).replace("execute_tool", "").strip() if payload.get("span_kind") == "tool" else None)
            if not tool:
                continue
            args = payload.get("args")
            if args is None and "gen_ai.tool.call.arguments" in attrs:
                args = attrs["gen_ai.tool.call.arguments"]
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
            record = {"tool": str(tool), "args": args if isinstance(args, dict) else {}, "order": len(ordered)}
            ordered.append(record)
            if span_id:
                by_span[span_id] = record
            else:
                pending.setdefault(str(tool), []).append(record)
        elif kind == "tool_result":
            record = by_span.get(span_id) if span_id else None
            tool = payload.get("tool")
            if record is None and tool and pending.get(str(tool)):
                record = pending[str(tool)].pop(0)
            if record is None:
                continue
            if "result" in payload:
                record["result"] = payload["result"]
            elif "gen_ai.tool.call.result" in attrs:
                result = attrs["gen_ai.tool.call.result"]
                try:  # OpenTelemetry attributes are scalars, so structured results arrive as JSON text
                    result = json.loads(result) if isinstance(result, str) else result
                except ValueError:
                    pass
                record["result"] = result
        elif kind == "error":
            record = by_span.get(span_id) if span_id else None
            if record is None:
                for candidate in reversed(ordered):
                    if "result" not in candidate and "error" not in candidate:
                        record = candidate
                        break
            if record is not None:
                record["error"] = {"type": str(payload.get("type", "Error"))[:60], "message": str(payload.get("message", ""))[:500]}
    responses = [r for r in ordered if "result" in r or "error" in r]
    return {"schema": "agentfabric.fixtures/1", "source_execution": execution["id"], "agent": execution["agent"],
            "revision": execution["revision"], "tool_responses": responses,
            # A recorded *error* alone is not external data to feed a harness; at least one real result is required.
            "has_responses": any("result" in r for r in ordered), "note": "Recorded from the failing execution after redaction."}
