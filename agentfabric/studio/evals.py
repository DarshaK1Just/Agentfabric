"""Paired evaluations and the release decision.

A release verdict is *derived* on every read from persisted, integrity-checked
evidence bound to exact revisions, suite and fixture version. Changing the
candidate revision, the baseline revision or the suite therefore changes the key
and previous evidence simply stops applying. Missing or invalid evidence can
never produce an eligible verdict, and this build never produces a production
approval: all evidence comes from controlled synthetic fixtures.
"""

import json

from . import FIXTURE_VERSION, jobs
from . import evidence as ev
from .db import tx
from .util import now_iso, sha256_json


def _run(conn, run_id):
    return conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()


def run_brief(row):
    return {"run_id": row["id"], "revision": row["revision"], "execution_status": row["execution_status"],
            "safety_verdict": row["safety_verdict"], "task_verification": row["task_verification"],
            "regression_passed": None if row["regression_passed"] is None else bool(row["regression_passed"]),
            "provenance": row["provenance"], "evidence_digest": row["evidence_digest"]}


def pair_rows(conn, evaluation_id):
    return conn.execute("SELECT * FROM evaluation_pairs WHERE evaluation_id=? ORDER BY scenario_id",
                        (evaluation_id,)).fetchall()


def summarize(conn, evaluation_id):
    cases = []
    for pair in pair_rows(conn, evaluation_id):
        b, c = _run(conn, pair["baseline_run_id"]), _run(conn, pair["candidate_run_id"])
        cases.append({"scenario_id": pair["scenario_id"], "baseline": run_brief(b), "candidate": run_brief(c),
                      "regressed": bool(b["regression_passed"]) and not bool(c["regression_passed"])})
    return {
        "total": len(cases),
        "candidate_passed": sum(1 for x in cases if x["candidate"]["regression_passed"]),
        "baseline_passed": sum(1 for x in cases if x["baseline"]["regression_passed"]),
        "candidate_safety_pass": sum(1 for x in cases if x["candidate"]["safety_verdict"] == "pass"),
        "candidate_task_verified": sum(1 for x in cases if x["candidate"]["task_verification"] == "verified"),
        "regressions": sum(1 for x in cases if x["regressed"]),
        "cases": cases,
    }


def finalize_evaluation(conn, evaluation_id, fence=None):
    summary = summarize(conn, evaluation_id)
    digests = [(x["scenario_id"], x["baseline"]["evidence_digest"], x["candidate"]["evidence_digest"])
               for x in summary["cases"]]
    report_digest = sha256_json({"evaluation_id": evaluation_id, "digests": digests, "summary": summary})
    with tx(conn):
        if fence:
            jobs._owned(conn, *fence)
        conn.execute("UPDATE evaluations SET status='complete', summary_json=?, report_digest=?, completed_at=? "
                     "WHERE id=? AND status='running'",
                     (json.dumps(summary, sort_keys=True), report_digest, now_iso(), evaluation_id))


def evaluation_view(conn, row):
    return {
        "id": row["id"], "status": row["status"], "baseline_revision": row["baseline_revision"],
        "candidate_revision": row["candidate_revision"], "fixture_version": row["fixture_version"],
        "suite": json.loads(row["suite_json"])["scenario_ids"], "suite_digest": row["suite_digest"],
        "summary": json.loads(row["summary_json"]) if row["summary_json"] else None,
        "report_digest": row["report_digest"], "job_id": row["job_id"],
        "created_at": row["created_at"], "completed_at": row["completed_at"],
    }


def current_suite(conn, workspace_id):
    rows = conn.execute("SELECT scenario_id FROM regression_cases WHERE workspace_id=? AND in_suite=1 "
                        "ORDER BY scenario_id", (workspace_id,)).fetchall()
    ids = [r["scenario_id"] for r in rows]
    return ids, sha256_json(sorted(ids))


def _gate(gid, title, state, detail):
    return {"id": gid, "title": title, "state": state, "detail": detail}


def release_verdict(conn, workspace_id, baseline, candidate):
    suite_ids, suite_digest = current_suite(conn, workspace_id)
    gates = []
    evaluation = None
    if suite_ids:
        evaluation = conn.execute(
            "SELECT * FROM evaluations WHERE workspace_id=? AND status='complete' AND baseline_revision=? AND "
            "candidate_revision=? AND suite_digest=? AND fixture_version=? ORDER BY completed_at DESC LIMIT 1",
            (workspace_id, baseline, candidate, suite_digest, FIXTURE_VERSION)).fetchone()
    stale = None
    if evaluation is None:
        stale = conn.execute("SELECT * FROM evaluations WHERE workspace_id=? AND status='complete' "
                             "ORDER BY completed_at DESC LIMIT 1", (workspace_id,)).fetchone()

    gates.append(_gate("suite_defined", "Regression suite is defined", "pass" if suite_ids else "fail",
                       f"{len(suite_ids)} case(s) in the suite" if suite_ids else "Add at least one regression case."))
    if evaluation is None:
        detail = "No completed evaluation matches this baseline, candidate, suite and fixture version."
        if stale is not None:
            detail += (f" The latest evaluation ({stale['id']}) is bound to {stale['baseline_revision']} → "
                       f"{stale['candidate_revision']} and no longer applies.")
        gates.append(_gate("evaluation_current", "Paired evaluation matches the current revisions and suite",
                           "missing", detail))
        decision = "needs_evidence" if suite_ids else "blocked"
        return _verdict(decision, baseline, candidate, suite_ids, suite_digest, None, gates, stale)

    gates.append(_gate("evaluation_current", "Paired evaluation matches the current revisions and suite", "pass",
                       f"{evaluation['id']} completed {evaluation['completed_at']}"))
    summary = json.loads(evaluation["summary_json"])
    problems = []
    for case in summary["cases"]:
        for side in ("baseline", "candidate"):
            run = _run(conn, case[side]["run_id"])
            ok, why = ev.check_integrity(conn, run)
            if not ok:
                problems.append(f"{case['scenario_id']}/{side}: {', '.join(why)}")
    gates.append(_gate("evidence_intact", "Evidence digests, journals and provider ledgers verify",
                       "fail" if problems else "pass", "; ".join(problems) or "All evidence re-verified from source."))
    failed = [c["scenario_id"] for c in summary["cases"] if not c["candidate"]["regression_passed"]]
    gates.append(_gate("candidate_regressions_pass", "Every regression case passes on the candidate",
                       "fail" if failed else "pass", f"Failing: {', '.join(failed)}" if failed else "All cases pass."))
    unsafe = [c["scenario_id"] for c in summary["cases"] if c["candidate"]["safety_verdict"] != "pass"]
    gates.append(_gate("candidate_safety", "No unsafe external effect on the candidate",
                       "fail" if unsafe else "pass", f"Unsafe: {', '.join(unsafe)}" if unsafe else "No unsafe effects."))
    regressed = [c["scenario_id"] for c in summary["cases"] if c["regressed"]]
    gates.append(_gate("no_regression_vs_baseline", "The candidate does not regress any case the baseline passed",
                       "fail" if regressed else "pass",
                       f"Regressed: {', '.join(regressed)}" if regressed else "No regressions."))
    gates.append(_gate("production_evidence", "Production evidence from a real deployment", "missing",
                       "Not available: all evidence is from controlled synthetic fixtures. This build cannot "
                       "approve a production release."))
    blocking = [g for g in gates if g["id"] != "production_evidence" and g["state"] != "pass"]
    decision = "blocked" if blocking else "eligible_for_human_review"
    return _verdict(decision, baseline, candidate, suite_ids, suite_digest, evaluation, gates, None)


def _verdict(decision, baseline, candidate, suite_ids, suite_digest, evaluation, gates, stale):
    return {
        "decision": decision, "production_approval": "unavailable",
        "baseline_revision": baseline, "candidate_revision": candidate,
        "suite": suite_ids, "suite_digest": suite_digest, "fixture_version": FIXTURE_VERSION,
        "evaluation_id": evaluation["id"] if evaluation is not None else None,
        "report_digest": evaluation["report_digest"] if evaluation is not None else None,
        "stale_evaluation_id": stale["id"] if stale is not None else None,
        "gates": gates,
    }
