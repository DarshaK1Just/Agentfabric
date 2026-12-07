"""Read models: run detail, timeline, failures. No writes, no adapter calls."""

import json

from agentfabric.errors import AgentFabricError

from . import FIXTURE_VERSION
from . import evidence as ev
from .artifacts import ArtifactError
from .journal_reader import JournalBusy, JournalReader
from .revisions import policy_hash as current_policy_hash
from .scenarios import CATALOG, P, read_jsonl

PUBLIC_VERDICT = ("execution_status", "safety_verdict", "task_verification")


def _short(value, n=10):
    return (value or "")[:n]


def _journal_title(e):
    k, p = e["kind"], e["payload"]
    step = p.get("step_id", "")
    table = {
        "RunAdmitted": ("lifecycle", "Run admitted", "Definition and input committed", "pass"),
        "PureStarted": ("tool_call", f"Step started: {step}", "Pure step dispatched", "pass"),
        "EffectIntent": ("tool_call", f"Effect intent committed: {step}",
                         f"Stable effect key {_short(p.get('effect_key'))}… persisted before dispatch", "hold"),
        "StepSucceeded": ("tool_call", f"Step committed: {step}", "Result recorded in the journal", "pass"),
        "StepFailed": ("tool_call", f"Step failed: {step}", p.get("error", {}).get("type", ""), "fail"),
        "EffectUncertain": ("fault", f"Effect outcome uncertain: {step}",
                            "Dispatch is blocked until independent evidence resolves it", "hold"),
        "EffectResolved": ("policy", f"Effect resolved from independent evidence: {step}",
                           f"{p.get('outcome')} via {p.get('evidence', {}).get('source')}", "pass"),
        "CapabilityRejected": ("policy", f"Capability denied before dispatch: {step}",
                               "No intent was written and no adapter was called", "hold"),
        "PureRecovered": ("lifecycle", f"Interrupted pure step recovered: {step}",
                          "Safe to re-execute because the step is pure", "hold"),
        "CancelRequested": ("lifecycle", "Cancellation requested", "", "hold"),
    }
    kind, title, detail, state = table.get(k, ("lifecycle", k, "", "hold"))
    return {"source": "journal", "authoritative": True, "kind": kind, "title": title, "detail": detail,
            "state": state, "journal_seq": e["seq"], "payload": {"kind": k, **{
                x: y for x, y in p.items() if x in ("step_id", "outcome", "attempt", "effect_key")}}}


def _agent_title(e):
    ev_, step = e["event"], e.get("step", "")
    table = {
        "phase_started": ("lifecycle", f"Executor {e.get('phase')} phase started",
                          "No journal: working memory is process-local", "hold"),
        "step_started": ("tool_call", f"Step started: {step}", f"attempt {e.get('attempt')}", "pass"),
        "step_succeeded": ("tool_call", f"Step succeeded: {step}", "", "pass"),
        "step_failed": ("tool_call", f"Step failed: {step}", f"{e.get('error')} → blind retry", "fail"),
        "run_finished": ("lifecycle", f"Executor finished: {e.get('status')}", "", "pass" if e.get("status") == "succeeded" else "fail"),
    }
    kind, title, detail, state = table[ev_]
    return {"source": "agent_log", "authoritative": False, "kind": kind, "title": title, "detail": detail,
            "state": state, "payload": {k: v for k, v in e.items() if k in ("step", "attempt", "phase", "status")}}


def _harness_item(h):
    kind = "fault" if h["kind"].startswith("fault") else ("policy" if h["kind"] != "execution_finished" else "lifecycle")
    return {"source": "harness", "authoritative": False, "kind": kind, "title": h["detail"],
            "detail": h["kind"].replace("_", " "), "state": h["state"],
            "payload": {k: v for k, v in h.items() if k in ("pid", "signal", "point", "step", "status")}}


def build_timeline(journal_events, agent_log, harness, checks):
    base = [_journal_title(e) for e in journal_events] if journal_events else [_agent_title(e) for e in agent_log]
    fault = [h for h in harness if h["kind"].startswith("fault")]
    after_uncertain = [h for h in harness if h["kind"] in ("reconciled", "reconcile_unavailable", "reconcile_inconclusive")]
    tail = [h for h in harness if h["kind"] in ("redispatch_blocked", "redispatch_leaked", "restart_blocked",
                                                  "restart_leaked", "execution_finished")]
    out = list(base)
    # Place the fault where the worker actually died: before the first recovery marker.
    marker = next((i for i, x in enumerate(out) if x["source"] == "journal" and x["journal_seq"] and
                   x["payload"]["kind"] in ("EffectUncertain", "PureRecovered")), None)
    if marker is None:
        marker = next((i for i, x in enumerate(out) if x["source"] == "agent_log" and x["title"].endswith("recover phase started")), len(out))
    for h in reversed(fault):
        out.insert(marker, _harness_item(h))
    for h in after_uncertain:
        idx = next((i for i, x in enumerate(out) if x["source"] == "journal" and x["payload"]["kind"] in ("EffectResolved", "EffectUncertain")
                    and (h["kind"] == "reconciled") == (x["payload"]["kind"] == "EffectResolved")), None)
        out.insert(len(out) if idx is None else idx + 1, _harness_item(h))
    out.extend(_harness_item(h) for h in tail)
    out.extend({"source": "verifier", "authoritative": True, "kind": "verifier", "title": c["title"],
                "detail": f"expected {c['expected']}; observed {c['observed']}", "state": c["state"],
                "payload": {"check": c["id"], "mandatory": c["mandatory"]}} for c in checks)
    for i, item in enumerate(out, start=1):
        item["seq"] = i
    return out


def flatten_ledger(ledgers):
    rows = []
    for name, snap in ledgers.items():
        for e in snap.get("effects", []):
            rows.append({"provider": name, "receipt_id": e["receipt"]["receipt_id"], "operation": e["operation"],
                         "subject": e["subject"], "amount": e["amount"], "effect_key": e["effect_key"]})
        for w in snap.get("writes", []):
            rows.append({"provider": name, "receipt_id": f"write-{w['ordinal']:05d}", "operation": "write",
                         "subject": f"{w['account_id']}.{w['field']}", "amount": None, "effect_key": None,
                         "principal": w["principal"]})
        for f in snap.get("fetches", []):
            rows.append({"provider": name, "receipt_id": f"fetch-{f['ordinal']:05d}", "operation": "fetch",
                         "subject": f["dataset"], "amount": None, "effect_key": None})
    return rows


def run_summary(row):
    return {
        "id": row["id"], "scenario_id": row["scenario_id"], "role": row["role"], "revision": row["revision"],
        "policy": row["policy"], "provenance": row["provenance"], "fixture_version": row["fixture_version"],
        "execution_status": row["execution_status"], "safety_verdict": row["safety_verdict"],
        "task_verification": row["task_verification"],
        "regression_passed": None if row["regression_passed"] is None else bool(row["regression_passed"]),
        "reproduces_run_id": row["reproduces_run_id"],
        "reproduced": None if row["reproduced"] is None else bool(row["reproduced"]),
        "job_id": row["job_id"], "evaluation_id": row["evaluation_id"],
        "created_at": row["created_at"], "completed_at": row["completed_at"],
        "evidence_digest": row["evidence_digest"],
    }


def run_detail(conn, row):
    detail = run_summary(row)
    detail.update({"policy_hash": row["policy_hash"], "runtime_identity": row["runtime_identity"],
                   "scenario": CATALOG[row["scenario_id"]]})
    complete = row["completed_at"] is not None
    if complete and row["execution_status"] != "abandoned":
        ok, problems = ev.check_integrity(conn, row)
        payload, digest = ev.load(conn, row["id"])
        detail["evidence"] = {"digest": digest, "integrity": {"ok": ok, "problems": problems}}
        if not ok or payload is None:
            detail["trusted"] = False
            for key in ("safety_verdict", "task_verification", "regression_passed"):
                detail[key] = None
            detail["verdict_withheld_reason"] = "evidence_integrity_failed"
            payload = payload or {}
        else:
            detail["trusted"] = True
        detail["checks"] = payload.get("checks", [])
        detail["ledger"] = flatten_ledger(payload.get("ledgers", {}))
        detail["call_log"] = payload.get("call_log", [])
        detail["replay"] = payload.get("replay")
        journal = payload.get("journal")
        detail["journal"] = None if journal is None else {k: journal[k] for k in ("namespace", "run_id", "seq", "head_hash")}
        detail["timeline"] = build_timeline([] if not journal else journal["events"], payload.get("agent_log", []),
                                            payload.get("harness", []), payload.get("checks", [])) if ok else []
        try:
            spec = ev.spec_from_row(conn, row) if ok else None  # files are only touched once integrity has passed
            if ok and spec.governed:
                with JournalReader(P(spec.run_dir).journal) as reader:
                    detail["checkpoints"] = reader.checkpoints(spec.namespace, spec.run_id)
            else:
                detail["checkpoints"] = []
        except (JournalBusy, AgentFabricError, FileNotFoundError, ArtifactError):
            detail["checkpoints"] = []
    else:
        detail.update({"evidence": None, "trusted": False, "checks": [], "ledger": [], "call_log": [],
                       "replay": None, "journal": None, "checkpoints": []})
        try:
            detail["timeline"] = _live_timeline(ev.spec_from_row(conn, row))
        except ArtifactError:
            detail["timeline"] = []
    return detail


def _live_timeline(spec):
    """Best-effort view of an in-flight run; may be empty if the writer holds a lock."""
    events = []
    try:
        if spec.governed and P(spec.run_dir).journal.exists():
            with JournalReader(P(spec.run_dir).journal) as reader:
                events = reader.events(spec.namespace, spec.run_id)
    except (JournalBusy, AgentFabricError, FileNotFoundError):
        events = []
    return build_timeline(events, read_jsonl(P(spec.run_dir).agent), read_jsonl(P(spec.run_dir).harness), [])


def _protection(conn, workspace_id, scenario_id, candidate_revision):
    case = conn.execute("SELECT * FROM regression_cases WHERE workspace_id=? AND scenario_id=?",
                        (workspace_id, scenario_id)).fetchone()
    in_suite = bool(case and case["in_suite"])
    if not candidate_revision:
        return {"state": "unknown", "reason": "no candidate revision supplied", "in_suite": in_suite}
    try:
        current_hash = current_policy_hash(candidate_revision)
    except KeyError:
        return {"state": "unknown", "reason": "unregistered candidate revision", "in_suite": in_suite}
    run = conn.execute(
        "SELECT * FROM runs WHERE workspace_id=? AND scenario_id=? AND role='candidate' AND revision=? "
        "AND policy_hash=? AND fixture_version=? AND completed_at IS NOT NULL AND execution_status!='abandoned' "
        "ORDER BY completed_at DESC LIMIT 1",
        (workspace_id, scenario_id, candidate_revision, current_hash, FIXTURE_VERSION)).fetchone()
    if run is None:
        return {"state": "unprotected", "reason": "no candidate run for this revision", "in_suite": in_suite,
                "revision": candidate_revision}
    ok, problems = ev.check_integrity(conn, run)
    if not ok:
        return {"state": "unprotected", "reason": "evidence failed integrity: " + ", ".join(problems),
                "in_suite": in_suite, "revision": candidate_revision, "run_id": run["id"]}
    passed = bool(run["regression_passed"])
    return {"state": "protected" if (passed and in_suite) else "unprotected",
            "reason": ("candidate passes the regression case" if passed else "candidate fails the case")
            + ("" if in_suite else "; case is not in the suite"),
            "in_suite": in_suite, "revision": candidate_revision, "run_id": run["id"]}


def failures(conn, workspace_id, candidate_revision=None):
    """Catalog cases with detection state from real baseline runs, plus observed external failures."""
    from .ingest import execution_view
    out = []
    for sid, entry in CATALOG.items():
        run = conn.execute(
            "SELECT * FROM runs WHERE workspace_id=? AND scenario_id=? AND role='baseline' AND completed_at IS NOT NULL "
            "AND execution_status!='abandoned' ORDER BY completed_at DESC LIMIT 1", (workspace_id, sid)).fetchone()
        detection = {"state": "not_run", "run_id": None}
        failed_checks, reproduced = [], None
        if run is not None:
            ok, problems = ev.check_integrity(conn, run)
            payload, _ = ev.load(conn, run["id"])
            failed_checks = [c for c in (payload or {}).get("checks", []) if c["state"] == "fail" and c["mandatory"]] if ok else []
            if not ok:
                detection = {"state": "evidence_invalid", "run_id": run["id"], "problems": problems}
            elif failed_checks:
                detection = {"state": "detected", "run_id": run["id"], "revision": run["revision"],
                             "detected_at": run["completed_at"], "provenance": run["provenance"]}
            else:
                detection = {"state": "not_reproduced", "run_id": run["id"], "revision": run["revision"]}
            rep = conn.execute(
                "SELECT reproduced FROM runs WHERE workspace_id=? AND scenario_id=? AND reproduces_run_id IS NOT NULL "
                "AND reproduced IS NOT NULL ORDER BY completed_at DESC LIMIT 1", (workspace_id, sid)).fetchone()
            reproduced = None if rep is None else bool(rep["reproduced"])
        out.append({"id": sid, "source_kind": "native", **entry, "detection": detection,
                    "observed": [{"check": c["id"], "title": c["title"], "expected": c["expected"], "observed": c["observed"]}
                                 for c in failed_checks],
                    "reproduced": reproduced, "protection": _protection(conn, workspace_id, sid, candidate_revision)})
    for row in conn.execute("SELECT * FROM external_executions WHERE workspace_id=? ORDER BY updated_at DESC",
                            (workspace_id,)):
        view = execution_view(conn, row)
        if view["status"] == "failed" or view["has_error"]:
            out.append({"id": f"observed:{row['id']}", "source_kind": "observed", "kind": "Observed", "code": "OBSERVED", "severity": "High",
                        "title": f"Observed failure in {row['agent']}", "agent": row["agent"],
                        "source": "Observed external execution", "scenario_id": None,
                        "description": "Reported by an external agent through the ingestion SDK.",
                        "expected": "n/a (not independently verified)", "impact": "Unknown",
                        "fault": "Reported by the agent", "owner": "-",
                        "detection": {"state": "observed", "run_id": None, "execution_id": row["id"]},
                        "observed": [], "reproduced": None,
                        "protection": {"state": "not_applicable", "reason": "External executions cannot be replayed or controlled."}})
    return out
