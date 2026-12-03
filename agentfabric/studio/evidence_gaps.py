"""Evidence gaps and authorized, read-only verification planning.

Gaps are derived from stored evidence only. A plan is a *proposal* of bounded read-only steps; nothing in it runs until an operator
approves that exact step, and a step re-checks the connector's current authority at approval and again at execution. Results are
new, separately stored evidence (``verification_evidence`` for provider reads, the step result for telemetry re-checks). Nothing
here repeats, retries, cancels or writes a business operation, grants a connector any capability, or changes a telemetry verdict.
When no authorized source can resolve a blocking gap the report abstains and says why.
"""
import json
from datetime import datetime, timedelta, timezone

from . import intelligence
from . import verification as vf
from .db import tx
from .util import new_id, now_iso, sha256_json

PLAN_TTL = timedelta(hours=24)
APPROVAL_TTL = timedelta(hours=1)
STALE_RUNNING_S = 300
BLOCK_MAP = {"manifest_changed": "authority_unverified", "credential_expired": "credential_expired", "not_verified": "authority_unverified",
             "configuration_changed_since_verification": "authority_unverified", "authority_changed_since_binding": "authority_unverified",
             "no_l3_grant": "no_l3_grant", "connector_removed": "provider_unavailable"}


class GapError(Exception):
    def __init__(self, code, message, status=422):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _gap(kind, blocks, why, resolvable_by, subject=None):
    gap = {"kind": kind, "blocks": blocks, "why_it_matters": why, "resolvable_by": resolvable_by}
    if subject:
        gap["subject"] = subject
    gap["gap_id"] = sha256_json({"kind": kind, "subject": subject or {}})[:12]
    return gap


def compute(conn, ws, trace_id):
    """(report, steps). ``report`` is the response body; ``steps`` carry the data needed to persist a plan."""
    comp = intelligence.trace_completeness(conn, ws, trace_id)
    if not comp["spans"]:
        return None
    spans = comp["spans"]
    head = conn.execute("SELECT ingest_seq FROM telemetry_traces WHERE workspace_id=? AND trace_id=?", (ws, trace_id)).fetchone()
    watermark = head["ingest_seq"] if head else 0
    errors = [s for s in spans if intelligence.is_error(s)]
    gaps, steps = [], []

    def step(action, resolves, **kw):
        steps.append({"action": action, "resolves": resolves, "side_effects": "none", **kw})

    if comp["reasons"]:
        gap = _gap("missing_spans", ["completeness", "root_cause", "business_outcome"],
                   "The stored spans have gaps (" + ", ".join(comp["reasons"]) + "), so neither completeness, a root cause nor a successful outcome can be asserted.",
                   ["await_late_telemetry", "ask_exporter_owner"], {"span_ids": comp["missing_parents"][:20]})
        gaps.append(gap)
        step("await_late_telemetry", [gap["gap_id"]], blocked_by=[], cost={"requests": 0})
        step("ask_exporter_owner", [gap["gap_id"]], blocked_by=["manual_action"], cost={"requests": 0})
    by_id = {s["span_id"]: s for s in spans}
    skewed = [s for s in spans if by_id.get(s.get("parent_span_id")) is not None and (
        int(s["start_ns"]) < int(by_id[s["parent_span_id"]]["start_ns"]) - intelligence.CLOCK_TOLERANCE_NS
        or int(s["end_ns"]) > int(by_id[s["parent_span_id"]]["end_ns"]) + intelligence.CLOCK_TOLERANCE_NS)]
    if skewed:
        gap = _gap("contradictory_timestamps", ["root_cause"], "Some spans lie outside their parent's time window, so ordering and latency evidence is unreliable.",
                   ["ask_exporter_owner"], {"span_ids": [s["span_id"] for s in skewed[:20]]})
        gaps.append(gap)
        step("ask_exporter_owner", [gap["gap_id"]], blocked_by=["manual_action"], cost={"requests": 0})

    attr = lambda key: next((str((s.get("attributes") or {}).get(key)) for s in comp["roots"] + spans if (s.get("attributes") or {}).get(key) not in (None, "")), None)
    bindings = vf.list_bindings(conn, ws)
    resolved_by_evidence, runnable = False, []
    blocked_summary = []
    for b in bindings:
        identifier = attr(b["id_attribute"])
        evidence = vf.latest_evidence(conn, ws, trace_id, b["id"])
        blocked = [BLOCK_MAP.get(p, "authority_unverified") for p in b["problems"]]
        if identifier is None:
            blocked.append("identifier_absent")
        if blocked:
            blocked_summary.append((b, sorted(set(blocked)), identifier))
            continue
        if evidence and evidence["identifier"] == identifier and evidence["status"] in ("ok", "not_found") and evidence["integrity"] \
                and evidence["trace_watermark"] >= watermark and evidence["classification"] not in ("unknown",):
            resolved_by_evidence = True
            continue
        runnable.append((b, identifier, evidence))

    claim_open = not errors  # a success (or an indeterminate outcome) is what needs independent confirmation; a failure is already an observation
    if not resolved_by_evidence and (claim_open or runnable):
        if runnable:
            first_read = all(e is None for _, _, e in runnable)
            # A reported failure still needs a read when a usable binding exists: whether the effect happened anyway decides if a retry
            # would duplicate it. With no usable binding a reported failure raises no gap (nothing could be proposed, and it is already an observation).
            why = ("A failure was reported but nothing independent shows whether the effect happened anyway; a retry could duplicate it."
                   if errors and first_read else
                   "No authorized independent read-back has established the business outcome." if first_read else
                   "The last independent read could not confirm the outcome (unknown or stale state).")
            gap = _gap("no_independent_outcome" if first_read else "unconfirmed_at_provider", ["business_outcome"], why, ["readonly_provider_read"],
                       {"trace_id": trace_id})
            gaps.append(gap)
            for b, identifier, _ in runnable:
                row = conn.execute("SELECT * FROM connector_instances WHERE id=? AND workspace_id=?", (b["connector_id"], ws)).fetchone()
                from . import connectors as cx
                step("readonly_provider_read", [gap["gap_id"]], binding_id=b["id"], connector_instance_id=b["connector_id"], provider=b["connector_name"],
                     object=b["object"], identifier=identifier, identifier_source={"kind": "span_attribute", "key": b["id_attribute"]},
                     requires={"capability": "L3", "granted": True, "authority_verified": True}, blocked_by=[], cost={"requests": 2},
                     connector_fingerprint=cx.fingerprint(row))
        elif claim_open:
            if blocked_summary:
                reasons = sorted({r for _, rs, _ in blocked_summary for r in rs})
                kind = ("identifier_not_in_telemetry" if reasons == ["identifier_absent"] else
                        "provider_authority_unverified" if set(reasons) & {"authority_unverified", "no_l3_grant", "credential_expired"} else "provider_unavailable")
                gap = _gap(kind, ["business_outcome"], "A verification binding exists but cannot be used now: " + ", ".join(reasons) + ".",
                           ["readonly_provider_read"], {"bindings": [b["id"] for b, _, _ in blocked_summary]})
                gaps.append(gap)
                for b, rs, identifier in blocked_summary:
                    step("readonly_provider_read", [gap["gap_id"]], binding_id=b["id"], connector_instance_id=b["connector_id"], provider=b["connector_name"],
                         object=b["object"], identifier=identifier, identifier_source={"kind": "span_attribute", "key": b["id_attribute"]},
                         requires={"capability": "L3", "granted": "no_l3_grant" not in rs, "authority_verified": not (set(rs) & {"authority_unverified", "credential_expired"})},
                         blocked_by=rs, cost={"requests": 2})
            else:
                gaps.append(_gap("no_independent_outcome", ["business_outcome"],
                                 "No verification binding exists, so no independent source has been authorized for this trace's outcome.", [], {"trace_id": trace_id}))
    for evidence_gap in vf.list_evidence(conn, ws, trace_id)[-1:]:
        if evidence_gap["status"] == "unavailable" and not any(g["kind"] == "provider_unavailable" for g in gaps):
            gaps.append(_gap("provider_unavailable", ["business_outcome"], "The last authorized read could not reach the provider: " + str(evidence_gap["reason"]) + ".",
                             ["readonly_provider_read"], {"evidence_id": evidence_gap["id"]}))
    runnable_steps = [s for s in steps if not s["blocked_by"]]
    blocking = [g for g in gaps if g["blocks"]]
    abstention = None
    if blocking and not runnable_steps:
        abstention = {"abstained": True, "reasons": ["No authorized, currently valid verification source can resolve: " + ", ".join(sorted({g["kind"] for g in blocking})) + "."]}
    elif not gaps:
        abstention = {"abstained": False, "reasons": []}
    return {"trace_id": trace_id, "trace_watermark": watermark, "gaps": gaps, "abstention": abstention,
            "observed_application_outcome": "failure_observed" if errors else "indeterminate" if comp["reasons"] else "success_claimed"}, steps


def _step_json(row, live_blocked=None):
    blocked = live_blocked if live_blocked is not None else []
    out = {"step_id": row["id"], "action": row["action"], "resolves": json.loads(row["resolves"]), "side_effects": "none",
           "authorization": {"state": row["authorization_state"]}, "can_run": not blocked and row["status"] in ("proposed", "approved"),
           "blocked_by": blocked, "status": row["status"], "cost": {"requests": row["cost_requests"]}}
    for key, col in (("connector_instance_id", "connector_id"), ("provider", "provider"), ("object", "object")):
        if row[col]:
            out[key] = row[col]
    if row["identifier_key"]:
        out["identifier_source"] = {"kind": "span_attribute", "key": row["identifier_key"]}
        out["identifier"] = row["identifier"]
    if row["binding_id"]:
        out["binding_id"] = row["binding_id"]
        out["requires"] = {"capability": "L3", "granted": "no_l3_grant" not in blocked, "authority_verified": not (set(blocked) & {"authority_unverified", "credential_expired"})}
    for key, col in (("approved_by", "approved_by"), ("approved_at", "approved_at"), ("expires_at", "approval_expires_at")):
        if row[col]:
            out["authorization"][key] = row[col]
    if row["result_json"]:
        out["result"] = json.loads(row["result_json"])
    return out


def proposed_plan(steps):
    """The unsaved plan shown with the gap report: no ids, nothing authorized."""
    return {"plan_id": None, "status": "proposed", "steps": [{
        "step_id": None, **{k: v for k, v in s.items() if k not in ("connector_fingerprint", "binding_id", "identifier")},
        **({"binding_id": s["binding_id"], "identifier": s["identifier"]} if s.get("binding_id") else {}),
        "authorization": {"state": "not_requested"}, "can_run": not s["blocked_by"]} for s in steps]}


def _live_blocked(conn, ws, row):
    """Re-derive, now, why a step could not run. Authority is checked every time, never trusted from when the plan was made."""
    if row["action"] in ("ask_exporter_owner", "human_review"):
        return ["manual_action"]
    if row["action"] != "readonly_provider_read":
        return []
    try:
        binding = vf.get_binding_row(conn, ws, row["binding_id"])
    except vf.VerificationError:
        return ["provider_unavailable"]
    problems = [BLOCK_MAP.get(p, "authority_unverified") for p in vf.binding_problems(conn, ws, binding)]
    from . import connectors as cx
    connector = conn.execute("SELECT * FROM connector_instances WHERE id=? AND workspace_id=?", (binding["connector_id"], ws)).fetchone()
    if connector is not None and cx.fingerprint(connector) != row["connector_fingerprint"]:
        problems.append("authority_unverified")
    if not row["identifier"]:
        problems.append("identifier_absent")
    return sorted(set(problems))


def create_plan(conn, ws, principal, trace_id):
    computed = compute(conn, ws, trace_id)
    if computed is None:
        raise GapError("not_found", "Trace not found", 404)
    report, steps = computed
    if not steps:
        raise GapError("nothing_to_plan", "There are no evidence gaps with steps to plan", 409)
    plan_id, now = new_id("vplan"), datetime.now(timezone.utc)
    digest = sha256_json({"trace": trace_id, "watermark": report["trace_watermark"], "gaps": [g["gap_id"] for g in report["gaps"]],
                          "steps": [(s["action"], s.get("binding_id"), s.get("identifier")) for s in steps]})
    with tx(conn):
        conn.execute("INSERT INTO verification_plans(id,workspace_id,trace_id,trace_watermark,status,gaps_json,abstention_json,plan_digest,created_by,created_at,expires_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (plan_id, ws, trace_id, report["trace_watermark"], "proposed", json.dumps(report["gaps"]),
                                                        json.dumps(report["abstention"]) if report["abstention"] else None, digest, principal.key_id, now_iso(), _iso(now + PLAN_TTL)))
        for seq, s in enumerate(steps, 1):
            conn.execute("INSERT INTO verification_steps(id,plan_id,workspace_id,seq,action,binding_id,connector_id,connector_fingerprint,provider,object,identifier,"
                         "identifier_key,resolves,cost_requests) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (new_id("vstep"), plan_id, ws, seq, s["action"], s.get("binding_id"), s.get("connector_instance_id"), s.get("connector_fingerprint"),
                          s.get("provider"), s.get("object"), s.get("identifier"), (s.get("identifier_source") or {}).get("key"), json.dumps(s["resolves"]),
                          (s.get("cost") or {}).get("requests", 0)))
    return get_plan(conn, ws, plan_id)


def _plan_row(conn, ws, plan_id):
    row = conn.execute("SELECT * FROM verification_plans WHERE id=? AND workspace_id=?", (plan_id, ws)).fetchone()
    if row is None:
        raise GapError("not_found", "Plan not found", 404)
    return row


def _step_row(conn, ws, plan_id, step_id):
    row = conn.execute("SELECT * FROM verification_steps WHERE id=? AND plan_id=? AND workspace_id=?", (step_id, plan_id, ws)).fetchone()
    if row is None:
        raise GapError("not_found", "Step not found", 404)
    return row


def get_plan(conn, ws, plan_id):
    plan = _plan_row(conn, ws, plan_id)
    expired = _parse(plan["expires_at"]) < datetime.now(timezone.utc)
    steps = conn.execute("SELECT * FROM verification_steps WHERE plan_id=? ORDER BY seq", (plan_id,)).fetchall()
    rendered = []
    for row in steps:
        step = _step_json(row, _live_blocked(conn, ws, row) if row["status"] in ("proposed", "approved") else [])
        if expired and row["status"] in ("proposed", "approved"):
            step["can_run"] = False
            step["blocked_by"] = sorted(set(step["blocked_by"]) | {"plan_expired"})
        rendered.append(step)
    done = sum(1 for r in steps if r["status"] in ("done", "failed", "refused"))
    status = "expired" if expired and done < len(steps) else "complete" if done == len(steps) else "partially_executed" if done else "proposed"
    return {"trace_id": plan["trace_id"], "trace_watermark": plan["trace_watermark"], "gaps": json.loads(plan["gaps_json"]),
            "abstention": json.loads(plan["abstention_json"]) if plan["abstention_json"] else None,
            "plan": {"plan_id": plan["id"], "status": status, "steps": rendered, "plan_digest": plan["plan_digest"], "created_by": plan["created_by"],
                     "created_at": plan["created_at"], "expires_at": plan["expires_at"]}}


def approve_step(conn, ws, principal, plan_id, step_id):
    plan, row = _plan_row(conn, ws, plan_id), None
    row = _step_row(conn, ws, plan_id, step_id)
    if _parse(plan["expires_at"]) < datetime.now(timezone.utc):
        raise GapError("plan_expired", "The plan has expired; create a new one", 409)
    if row["action"] in ("ask_exporter_owner", "human_review"):
        raise GapError("manual_step", "This step is a manual action and cannot be executed here", 409)
    stale_running = row["status"] == "running" and row["started_at"] and (datetime.now(timezone.utc) - _parse(row["started_at"])).total_seconds() > STALE_RUNNING_S
    if row["status"] not in ("proposed", "approved", "failed", "refused") and not stale_running:
        raise GapError("step_not_approvable", f"A step that is {row['status']} cannot be approved", 409)
    blocked = _live_blocked(conn, ws, row)
    if blocked:
        raise GapError("step_blocked", "The step cannot run now: " + ", ".join(blocked), 409)
    now = datetime.now(timezone.utc)
    with tx(conn):
        conn.execute("UPDATE verification_steps SET authorization_state='approved', approved_by=?, approved_at=?, approval_expires_at=?, status='approved', "
                     "result_json=NULL WHERE id=?", (principal.key_id, _iso(now), _iso(now + APPROVAL_TTL), step_id))
    return get_plan(conn, ws, plan_id)


def execute_step(conn, ws, principal, plan_id, step_id, providers):
    """Run one approved step. Idempotent: an executed step returns its stored result and never reads the provider again."""
    plan, row = _plan_row(conn, ws, plan_id), _step_row(conn, ws, plan_id, step_id)
    if row["status"] in ("done", "failed", "refused"):
        out = get_plan(conn, ws, plan_id)
        out["already_executed"] = True
        return out
    now = datetime.now(timezone.utc)
    refusal = None
    if _parse(plan["expires_at"]) < now:
        refusal = "plan_expired"
    elif row["authorization_state"] != "approved" or row["status"] != "approved":
        refusal = "not_authorized"
    elif not row["approval_expires_at"] or _parse(row["approval_expires_at"]) < now:
        refusal = "approval_expired"
    else:
        blocked = _live_blocked(conn, ws, row)
        refusal = blocked[0] if blocked else None
    if refusal:
        with tx(conn):
            if refusal in ("approval_expired",):
                conn.execute("UPDATE verification_steps SET authorization_state='expired' WHERE id=?", (step_id,))
        raise GapError("step_refused", f"Execution refused: {refusal}", 409)
    with tx(conn, key=f"verify-step:{step_id}"):
        claimed = conn.execute("UPDATE verification_steps SET status='running', started_at=? WHERE id=? AND status='approved'", (now_iso(), step_id)).rowcount
    if not claimed:
        raise GapError("step_in_progress", "This step is already running", 409)
    result, evidence_id, status = {}, None, "done"
    try:
        if row["action"] == "readonly_provider_read":
            binding = vf.get_binding_row(conn, ws, row["binding_id"])
            head = conn.execute("SELECT ingest_seq FROM telemetry_traces WHERE workspace_id=? AND trace_id=?", (ws, plan["trace_id"])).fetchone()
            evidence = vf.read_and_record(conn, ws, binding, plan["trace_id"], head["ingest_seq"] if head else plan["trace_watermark"], row["identifier"],
                                          providers, plan_id=plan_id, step_id=step_id)
            evidence_id = evidence["id"]
            result = {"kind": "provider_read", "evidence_id": evidence_id, "status": evidence["status"], "classification": evidence["classification"],
                      "provider_account": evidence["provider_account"], "provider_environment": evidence["provider_environment"], "observed_at": evidence["observed_at"]}
            if evidence["status"] == "unavailable":
                status = "failed"
        elif row["action"] == "await_late_telemetry":
            comp = intelligence.trace_completeness(conn, ws, plan["trace_id"])
            head = conn.execute("SELECT ingest_seq FROM telemetry_traces WHERE workspace_id=? AND trace_id=?", (ws, plan["trace_id"])).fetchone()
            before = [g for g in json.loads(plan["gaps_json"]) if g["kind"] == "missing_spans"]
            result = {"kind": "telemetry_recheck", "watermark_at_plan": plan["trace_watermark"], "watermark_now": head["ingest_seq"] if head else None,
                      "gaps_now": comp["reasons"], "gap_resolved": not comp["reasons"] and bool(before), "observed_at": now_iso()}
    except vf.VerificationError as exc:
        status, result = "refused", {"kind": "refused", "reason": exc.code}
    except Exception as exc:  # the step must end in a recorded state, never stay 'running' on an unexpected error
        status, result = "failed", {"kind": "error", "reason": type(exc).__name__}
    with tx(conn):
        conn.execute("UPDATE verification_steps SET status=?, result_json=?, evidence_id=?, executed_at=? WHERE id=?",
                     (status, json.dumps(result), evidence_id, now_iso(), step_id))
    return get_plan(conn, ws, plan_id)
