"""Release assurance: registered agent versions, regression suites, and revision-bound release checks.

A release check answers one question for one candidate revision: is there enough *current, independently verified*
evidence that it is safe to ship? Its outcome is one of
  pass                   every threshold was met with enough decided evidence
  fail                   a threshold was violated (absolute pass rate, or a regression against the baseline)
  blocked                the evidence needed cannot be gathered at all (version not registered, provider blocked)
  insufficient_evidence  too few finished executions, or too many inconclusive ones, to decide
Evidence is bound to a revision: only executions that reported exactly that revision are considered. A check records
the digest of the evidence set it used; when later executions arrive for either revision the check reports ``stale``.
"""
import json
import re

from . import contract_service as cs
from . import contracts as C
from . import ingest
from .db import tx
from .util import new_id, now_iso, sha256_json

EXIT_CODES = {"pass": 0, "fail": 1, "blocked": 2, "insufficient_evidence": 3}
REPORT_SCHEMA = "agentfabric.release_report/1"
ASSURANCE_POLICY_REVISION = 2  # Provider identity requirements cannot be opted out.
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}$")
SHA = re.compile(r"^[0-9a-f]{7,64}$")
DIGEST = re.compile(r"^(sha256:)?[0-9a-f]{64}$")
MAX_TRIALS = 25
BLOCKING_REASONS = {"provider_blocked", "provider_not_configured", "provider_auth_rejected"}
DEFAULTS = {"min_trials": 3, "min_pass_rate": 1.0, "max_regression": 0.0, "max_inconclusive": 0,
            "require_object_authority": True}


class ReleaseError(ValueError):
    def __init__(self, code, message, status=422):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


# ------------------------------------------------------------------ agent versions
def register_version(conn, workspace_id, agent, revision, commit_sha=None, config_digest=None, artifact_digest=None, label=None):
    if not NAME.match(agent or "") or not re.fullmatch(r"[A-Za-z0-9._\-/]{1,80}", revision or ""):
        raise ReleaseError("invalid_version", "agent and revision are required (revision is what the agent reports on its events)")
    if commit_sha is not None and not SHA.match(commit_sha):
        raise ReleaseError("invalid_version", "commit_sha must be a hex git SHA")
    for value in (config_digest, artifact_digest):
        if value is not None and not DIGEST.match(value):
            raise ReleaseError("invalid_version", "digests must be sha256 hex")
    with tx(conn):
        row = conn.execute("SELECT * FROM agent_versions WHERE workspace_id=? AND agent=? AND revision=?",
                           (workspace_id, agent, revision)).fetchone()
        if row is not None:
            same = (row["commit_sha"], row["config_digest"], row["artifact_digest"]) == (commit_sha, config_digest, artifact_digest)
            if not same:
                raise ReleaseError("version_conflict", "This revision is already registered with different identities; versions are immutable", 409)
            return row, False
        vid = new_id("ver")
        conn.execute("INSERT INTO agent_versions(id,workspace_id,agent,revision,commit_sha,config_digest,artifact_digest,label,created_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?)", (vid, workspace_id, agent, revision, commit_sha, config_digest, artifact_digest, label, now_iso()))
    return conn.execute("SELECT * FROM agent_versions WHERE id=?", (vid,)).fetchone(), True


def version_view(row):
    return {k: row[k] for k in ("id", "agent", "revision", "commit_sha", "config_digest", "artifact_digest", "label", "created_at")}


# ------------------------------------------------------------------ suites
def validate_suite(conn, workspace_id, spec):
    if not isinstance(spec, dict) or set(spec) - {"contracts", "thresholds", "description"}:
        raise ReleaseError("invalid_suite", "A suite is {contracts, thresholds}")
    ids = spec.get("contracts")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 20 or len(set(ids)) != len(ids):
        raise ReleaseError("invalid_suite", "contracts is a list of 1 to 20 distinct contract ids")
    for cid in ids:
        found = conn.execute("SELECT spec_json FROM contracts WHERE id=? AND workspace_id=?", (cid, workspace_id)).fetchone() if isinstance(cid, str) else None
        if found is None:
            raise ReleaseError("invalid_suite", "Unknown contract id in suite")
        if not any(a.get("mandatory", True) for a in json.loads(found["spec_json"])["assertions"]):
            raise ReleaseError("contract_not_assurance_capable",
                               "A suite can only pin contracts with at least one mandatory assertion; an informational contract "
                               "establishes nothing", 422)
    th = {**DEFAULTS, **(spec.get("thresholds") or {})}
    if set(th) - set(DEFAULTS):
        raise ReleaseError("invalid_suite", "Unknown threshold")
    if not (isinstance(th["min_trials"], int) and 1 <= th["min_trials"] <= MAX_TRIALS):
        raise ReleaseError("invalid_suite", f"min_trials must be 1 to {MAX_TRIALS}")
    for key in ("min_pass_rate", "max_regression"):
        if isinstance(th[key], bool) or not isinstance(th[key], (int, float)) or not 0 <= th[key] <= 1:
            raise ReleaseError("invalid_suite", f"{key} must be between 0 and 1")
    if not isinstance(th["require_object_authority"], bool):
        raise ReleaseError("invalid_suite", "require_object_authority is a boolean")
    if not isinstance(th["max_inconclusive"], int) or th["max_inconclusive"] < 0:
        raise ReleaseError("invalid_suite", "max_inconclusive must be a non-negative integer")
    # pin each contract by digest: a suite means the same thing forever
    pinned = [{"id": cid, "digest": conn.execute("SELECT digest FROM contracts WHERE id=?", (cid,)).fetchone()["digest"]} for cid in ids]
    return {"contracts": pinned, "thresholds": th, "description": spec.get("description")}


def register_suite(conn, workspace_id, name, spec):
    if not NAME.match(name or ""):
        raise ReleaseError("invalid_name", "Invalid suite name")
    normal = validate_suite(conn, workspace_id, spec)
    dig = sha256_json(normal)
    with tx(conn):
        same = conn.execute("SELECT * FROM suites WHERE workspace_id=? AND digest=?", (workspace_id, dig)).fetchone()
        if same is not None:
            return same, False
        version = conn.execute("SELECT COALESCE(MAX(version),0) FROM suites WHERE workspace_id=? AND name=?", (workspace_id, name)).fetchone()[0] + 1
        sid = new_id("sui")
        conn.execute("INSERT INTO suites(id,workspace_id,name,version,spec_json,digest,created_at) VALUES (?,?,?,?,?,?,?)",
                     (sid, workspace_id, name, version, json.dumps(normal, sort_keys=True), dig, now_iso()))
    return conn.execute("SELECT * FROM suites WHERE id=?", (sid,)).fetchone(), True


def suite_view(row):
    return {"id": row["id"], "name": row["name"], "version": row["version"], "digest": row["digest"],
            "created_at": row["created_at"], "spec": json.loads(row["spec_json"])}


# ------------------------------------------------------------------ evidence and checks
def finished_executions(conn, workspace_id, version):
    """The most recent finished executions that reported exactly this revision (evidence is revision-bound)."""
    return [r for r in conn.execute(
        "SELECT * FROM external_executions WHERE workspace_id=? AND agent=? AND revision=? AND status!='running' "
        "ORDER BY started_at DESC, id DESC LIMIT ?", (workspace_id, version["agent"], version["revision"], MAX_TRIALS)).fetchall()]


def evidence_set(conn, workspace_id, version):
    rows = conn.execute("SELECT id, event_count, head_hash FROM external_executions WHERE workspace_id=? AND agent=? AND revision=? "
                        "AND status!='running' ORDER BY id", (workspace_id, version["agent"], version["revision"])).fetchall()
    return [[r["id"], r["event_count"], r["head_hash"]] for r in rows]


def _stats(conn, workspace_id, contract_row, executions, providers):
    outcomes, reasons, fails, evaluations = [], {}, {}, []
    for ex in executions:
        got = cs.evaluate_execution(conn, workspace_id, contract_row, ex["id"], providers)
        outcomes.append(got["verdict"])
        evaluations.append({"id": got["id"], "execution_id": ex["id"], "result_digest": got["result_digest"]})
        for a in got["result"]["assertions"]:
            if a["status"] == "unknown":
                reasons[a["reason"]] = reasons.get(a["reason"], 0) + 1
            if a["status"] == "fail" and a["mandatory"]:
                fails[a["id"]] = fails.get(a["id"], 0) + 1
    n = len(outcomes)
    passed, failed, inconclusive = outcomes.count("pass"), outcomes.count("fail"), outcomes.count("inconclusive")
    return {"trials": n, "passed": passed, "failed": failed, "inconclusive": inconclusive,
            "pass_rate": (passed / n) if n else None, "unknown_reasons": reasons, "failing_assertions": fails,
            "evaluations": evaluations}


def run_check(conn, workspace_id, suite_row, candidate, baseline, providers):
    suite = json.loads(suite_row["spec_json"])
    th = suite["thresholds"]
    per_contract, notes, outcome_hits = [], [], {"fail": [], "blocked": [], "insufficient": []}
    cand_exec = finished_executions(conn, workspace_id, candidate)
    base_exec = finished_executions(conn, workspace_id, baseline) if baseline is not None else []
    for pinned in suite["contracts"]:
        row = cs.get(conn, workspace_id, pinned["id"])
        if row["digest"] != pinned["digest"]:
            raise ReleaseError("suite_contract_drift", "A pinned contract no longer matches its digest", 409)
        spec_of = json.loads(row["spec_json"])
        if th.get("require_object_authority", True):
            unbound = [a["id"] for a in spec_of["assertions"] if a.get("mandatory", True)
                       and a["type"] in ("receipt", "claim_matches_provider", "provider_state")
                       and getattr((providers or {}).get(a.get("provider")), "kind", None) == "stripe_test" and not a.get("authority")]
            if unbound:
                outcome_hits["insufficient"].append(
                    f"{row['name']} v{row['version']}: provider objects are not bound to the request ({', '.join(unbound)}); add an "
                    "'authority' binding so a verified object must belong to THIS request")
        hi = [a["id"] for a in spec_of["assertions"] if a.get("mandatory", True) and a["type"] in ("receipt", "claim_matches_provider", "provider_state")
              and getattr((providers or {}).get(a.get("provider")), "workspace_credential", False)
              and not (a.get("provider_account") and a.get("environment"))]
        if hi:
            outcome_hits["insufficient"].append(
                f"{row['name']} v{row['version']}: high-assurance verification with a workspace credential must declare the expected "
                f"'provider_account' and 'environment' ({', '.join(hi)})")
        if not any(a.get("mandatory", True) for a in spec_of["assertions"]):
            outcome_hits["insufficient"].append(f"{row['name']} v{row['version']}: the contract has no mandatory assertion, so it "
                                                "cannot establish release assurance")
        cand = _stats(conn, workspace_id, row, cand_exec, providers)
        base = _stats(conn, workspace_id, row, base_exec, providers) if baseline is not None else None
        entry = {"contract": {"id": row["id"], "name": row["name"], "version": row["version"], "digest": row["digest"]},
                 "candidate": cand, "baseline": base, "findings": []}
        label = f"{row['name']} v{row['version']}"
        if cand["trials"] < th["min_trials"]:
            outcome_hits["insufficient"].append(f"{label}: {cand['trials']} finished executions, need {th['min_trials']}")
        if cand["failed"] and (cand["pass_rate"] or 0) < th["min_pass_rate"]:
            outcome_hits["fail"].append(f"{label}: candidate pass rate {cand['pass_rate']:.2f} below {th['min_pass_rate']}")
        if cand["inconclusive"]:
            blocked = set(cand["unknown_reasons"]) & BLOCKING_REASONS
            if blocked and cand["inconclusive"] == cand["trials"]:
                outcome_hits["blocked"].append(f"{label}: independent verification unavailable ({', '.join(sorted(blocked))})")
            elif cand["inconclusive"] > th["max_inconclusive"]:
                outcome_hits["insufficient"].append(f"{label}: {cand['inconclusive']} inconclusive executions (allowed {th['max_inconclusive']})")
        if cand["pass_rate"] is not None and cand["pass_rate"] < th["min_pass_rate"] and not cand["failed"] and cand["inconclusive"]:
            outcome_hits["insufficient"].append(f"{label}: only {cand['passed']} of {cand['trials']} executions verified as passing")
        if base is not None and base["trials"] >= th["min_trials"] and cand["pass_rate"] is not None and base["pass_rate"] is not None:
            drop = base["pass_rate"] - cand["pass_rate"]
            if drop > th["max_regression"] + 1e-9:
                outcome_hits["fail"].append(f"{label}: regression, pass rate {base['pass_rate']:.2f} -> {cand['pass_rate']:.2f}")
        elif base is not None:
            # A regression comparison was explicitly requested. It cannot be skipped and still pass.
            why = (f"baseline has only {base['trials']} finished executions (need {th['min_trials']})" if base["trials"] < th["min_trials"]
                   else "baseline executions could not be verified" if base["pass_rate"] is None
                   else "candidate has no verified pass rate to compare" if cand["pass_rate"] is None else None)
            if why:
                outcome_hits["insufficient"].append(f"{label}: regression comparison requested but {why}")
        if base is not None and base["trials"] >= th["min_trials"] and base["inconclusive"] > th["max_inconclusive"]:
            outcome_hits["insufficient"].append(f"{label}: baseline has {base['inconclusive']} inconclusive executions "
                                                f"(allowed {th['max_inconclusive']}), so the comparison is not trustworthy")
        per_contract.append(entry)
    if outcome_hits["fail"]:
        outcome, findings = "fail", outcome_hits["fail"]
    elif outcome_hits["blocked"]:
        outcome, findings = "blocked", outcome_hits["blocked"]
    elif outcome_hits["insufficient"]:
        outcome, findings = "insufficient_evidence", outcome_hits["insufficient"]
    else:
        outcome, findings = "pass", []
    ev_set = {"candidate": evidence_set(conn, workspace_id, candidate),
              "baseline": evidence_set(conn, workspace_id, baseline) if baseline is not None else None}
    report = {"schema": REPORT_SCHEMA, "assurance_policy_revision": ASSURANCE_POLICY_REVISION, "outcome": outcome, "exit_code": EXIT_CODES[outcome], "findings": findings, "notes": notes,
              "suite": {"id": suite_row["id"], "name": suite_row["name"], "version": suite_row["version"], "digest": suite_row["digest"],
                        "thresholds": th},
              "candidate": version_view(candidate), "baseline": version_view(baseline) if baseline is not None else None,
              "contracts": per_contract, "evidence_set_digest": sha256_json(ev_set)}
    return report, ev_set


def create_check(conn, workspace_id, suite_row, candidate, baseline, providers):
    report, ev_set = run_check(conn, workspace_id, suite_row, candidate, baseline, providers)
    cid = new_id("rel")
    report["id"] = cid
    report["created_at"] = now_iso()
    digest = sha256_json({k: v for k, v in report.items() if k != "report_digest"})
    report["report_digest"] = digest
    with tx(conn):
        conn.execute("INSERT INTO release_checks(id,workspace_id,suite_id,suite_digest,candidate_version_id,baseline_version_id,outcome,"
                     "report_json,report_digest,evidence_set_digest,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (cid, workspace_id, suite_row["id"], suite_row["digest"], candidate["id"], baseline["id"] if baseline else None,
                      report["outcome"], json.dumps(report), digest, report["evidence_set_digest"], report["created_at"]))
    return check_view(conn, conn.execute("SELECT * FROM release_checks WHERE id=?", (cid,)).fetchone())


def transitive_integrity(conn, row, report):
    """Everything the stored release decision rests on, re-verified NOW. Any malformed or missing piece fails closed.

    The release row and the committed report must agree; the suite and every pinned contract must still match their digests;
    every evaluation the report names must be intact (complete-result digest) and must still describe the execution as it is
    stored: the telemetry chain re-verifies and its head and size are the ones the evaluation was computed from."""
    problems = []
    try:
        if row["outcome"] != report.get("outcome"):
            problems.append("release_row_disagrees_with_report")
        suite = conn.execute("SELECT * FROM suites WHERE id=? AND workspace_id=?", (row["suite_id"], row["workspace_id"])).fetchone()
        if suite is None or sha256_json(json.loads(suite["spec_json"])) != suite["digest"] or suite["digest"] != row["suite_digest"]:
            problems.append("suite_changed")
        for entry in report["contracts"]:
            contract = conn.execute("SELECT * FROM contracts WHERE id=? AND workspace_id=?", (entry["contract"]["id"], row["workspace_id"])).fetchone()
            if contract is None or C.digest(json.loads(contract["spec_json"])) != contract["digest"] or contract["digest"] != entry["contract"]["digest"]:
                problems.append("contract_definition_changed")
            for side in ("candidate", "baseline"):
                for ref in ((entry.get(side) or {}).get("evaluations") or []):
                    stored = conn.execute("SELECT * FROM contract_evaluations WHERE id=? AND workspace_id=?", (ref["id"], row["workspace_id"])).fetchone()
                    if stored is None or not cs.evaluation_intact(stored) or stored["result_digest"] != ref["result_digest"]:
                        problems.append("evaluation_changed")
                        continue
                    execution = conn.execute("SELECT * FROM external_executions WHERE id=? AND workspace_id=?", (stored["execution_id"], row["workspace_id"])).fetchone()
                    seen = json.loads(stored["result_json"])["execution"]
                    if (execution is None or not ingest.verify_execution(conn, execution["id"])["ok"]
                            or execution["head_hash"] != seen.get("head_hash") or execution["event_count"] != seen.get("event_count")):
                        problems.append("telemetry_changed")
    except (KeyError, TypeError, ValueError, AttributeError):
        problems.append("malformed_evidence")
    return sorted(set(problems))


def check_view(conn, row):
    """Adds freshness: a check is stale when evidence for either revision changed after it ran, and tampered when its
    stored report no longer matches its digest OR anything it transitively rests on no longer verifies."""
    report = json.loads(row["report_json"])
    intact = sha256_json({k: v for k, v in report.items() if k != "report_digest"}) == row["report_digest"]
    problems = transitive_integrity(conn, row, report) if intact else ["report_digest_mismatch"]
    intact = intact and not problems
    cand = conn.execute("SELECT * FROM agent_versions WHERE id=?", (row["candidate_version_id"],)).fetchone()
    base = conn.execute("SELECT * FROM agent_versions WHERE id=?", (row["baseline_version_id"],)).fetchone() if row["baseline_version_id"] else None
    now_set = {"candidate": evidence_set(conn, row["workspace_id"], cand),
               "baseline": evidence_set(conn, row["workspace_id"], base) if base is not None else None}
    policy_current = report.get("assurance_policy_revision") == ASSURANCE_POLICY_REVISION
    stale = sha256_json(now_set) != row["evidence_set_digest"] or not policy_current
    return {"id": row["id"], "outcome": row["outcome"], "created_at": row["created_at"], "stale": stale,
            "report_intact": intact, "integrity_problems": problems,
            "policy_current": policy_current, "stale_reason": None if policy_current else "assurance_policy_changed",
            "valid_for_release": row["outcome"] == "pass" and report.get("outcome") == "pass" and intact and not stale,
            "report_digest": row["report_digest"], "report": report}
