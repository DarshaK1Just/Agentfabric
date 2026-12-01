"""Reproduction harnesses, cases and runs.

A *harness* is customer code that re-runs their agent logic against **recorded** tool responses. It is stored
(digest-bound, versioned, immutable) and validated by *parsing only*; it is never imported or executed in
this process. Execution happens exclusively inside the isolated sandbox (``sandbox.py``), which is disabled
unless an operator enables it.

A reproduction shows that a failure *condition* recurs in isolation under the recorded inputs. It is exactly as
trustworthy as the harness the customer wrote, and it is not proof of a root cause.
"""

import ast
import json
import re

from . import jobs
from .db import tx
from .incidents import build_fixtures, load_events, normalize_message
import time

from .sandbox import Limits, SandboxBusy, SandboxUnavailable, get_sandbox
from .util import new_id, now_iso, sha256_json, sha256_text

MAX_CODE = 65536
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}$")


class ReproError(Exception):
    def __init__(self, code, status=422, message=""):
        super().__init__(code)
        self.code, self.status, self.message = code, status, message or code.replace("_", " ")


def validate_harness(name, code):
    if not NAME.match(name or ""):
        raise ReproError("invalid_name", message="Use 1-64 letters, digits, spaces, dots, dashes or underscores")
    if not isinstance(code, str) or not code.strip() or len(code.encode("utf-8")) > MAX_CODE or "\x00" in code:
        raise ReproError("invalid_code", message=f"Harness code must be non-empty text up to {MAX_CODE} bytes")
    try:
        tree = ast.parse(code)  # parsing only: the code is never executed here
    except (SyntaxError, ValueError, RecursionError):
        raise ReproError("invalid_code", message="The harness is not valid Python") from None
    runs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run" and len(n.args.args) >= 1]
    if not runs:
        raise ReproError("invalid_harness", message="Define a top-level function run(ctx)")


def register_harness(conn, workspace_id, name, code):
    validate_harness(name, code)
    digest = sha256_text(code)
    with tx(conn):
        existing = conn.execute("SELECT * FROM harnesses WHERE workspace_id=? AND code_digest=?",
                                (workspace_id, digest)).fetchone()
        if existing is not None:
            return existing, False
        version = (conn.execute("SELECT COALESCE(MAX(version),0) FROM harnesses WHERE workspace_id=? AND name=?",
                                (workspace_id, name)).fetchone()[0]) + 1
        harness_id = new_id("hrn")
        conn.execute("INSERT INTO harnesses(id,workspace_id,name,version,language,code,code_digest,created_at) "
                     "VALUES (?,?,?,?, 'python',?,?,?)", (harness_id, workspace_id, name, version, code, digest, now_iso()))
    return conn.execute("SELECT * FROM harnesses WHERE id=?", (harness_id,)).fetchone(), True


def harness_view(row, with_code=False):
    view = {"id": row["id"], "name": row["name"], "version": row["version"], "language": row["language"],
            "code_digest": row["code_digest"], "created_at": row["created_at"], "immutable": True}
    if with_code:
        view["code"] = row["code"]
    return view


def create_case(conn, workspace_id, incident, name, harness_id):
    if not NAME.match(name or ""):
        raise ReproError("invalid_name")
    if harness_id is not None:
        if conn.execute("SELECT 1 FROM harnesses WHERE id=? AND workspace_id=?", (harness_id, workspace_id)).fetchone() is None:
            raise ReproError("not_found", 404, "Harness not found")
    execution = conn.execute("SELECT * FROM external_executions WHERE id=?", (incident["representative_execution_id"],)).fetchone()
    fixtures = build_fixtures(load_events(conn, execution["id"]), execution)
    expected = {"error_type": incident["error_type"], "pattern": incident["error_pattern"], "tool": incident["tool"]}
    case_id = new_id("case")
    with tx(conn):
        conn.execute(
            "INSERT INTO repro_cases(id,workspace_id,incident_id,name,harness_id,fixtures_json,fixtures_digest,expected_json,"
            "source_execution_id,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (case_id, workspace_id, incident["id"], name, harness_id, json.dumps(fixtures, sort_keys=True),
             sha256_json(fixtures), json.dumps(expected, sort_keys=True), execution["id"], now_iso()))
    return conn.execute("SELECT * FROM repro_cases WHERE id=?", (case_id,)).fetchone()


def case_view(conn, row, settings):
    fixtures = json.loads(row["fixtures_json"])
    runner_ok, runner_reason = get_sandbox(settings).available()
    missing = []
    if not fixtures["has_responses"]:
        missing.append("recorded_tool_responses")
    if row["harness_id"] is None:
        missing.append("harness")
    if not runner_ok:
        missing.append("isolated_runner")
    last = conn.execute("SELECT id,status,reproduced,completed_at FROM repro_runs WHERE case_id=? ORDER BY created_at DESC LIMIT 1",
                        (row["id"],)).fetchone()
    return {
        "id": row["id"], "incident_id": row["incident_id"], "name": row["name"], "harness_id": row["harness_id"],
        "fixtures_digest": row["fixtures_digest"], "tool_responses": len(fixtures["tool_responses"]),
        "expected": json.loads(row["expected_json"]), "source_execution_id": row["source_execution_id"],
        "created_at": row["created_at"], "runnable": not missing, "missing_prerequisites": missing,
        "runner_reason": None if runner_ok else runner_reason,
        "last_run": None if last is None else {"id": last["id"], "status": last["status"],
                                                "reproduced": None if last["reproduced"] is None else bool(last["reproduced"]),
                                                "completed_at": last["completed_at"]},
    }


# ---------------------------------------------------------------- judging
def judge(expected, result):
    """Decide whether the sandbox run reproduced the expected failure condition.

    ``reproduced`` is True/False only when the run is trustworthy; otherwise None (inconclusive) with a reason.
    """
    if result.timed_out:
        return None, "timeout", {}
    if result.oom_killed:
        return None, "out_of_memory", {}
    if result.payload is None:
        return None, "no_trusted_result", {}
    # Isolation is judged from the HOST's view of the container (docker inspect), which the harness cannot influence.
    # In-container probes are supplementary only: the harness shares their output stream.
    if not result.attestation.get("attested"):
        return None, "isolation_not_enforced", {"attestation": result.attestation}
    outcome = result.payload.get("outcome", {})
    if outcome.get("status") == "completed":
        return False, "failure_did_not_occur", {"result": outcome.get("result")}
    etype, message = str(outcome.get("error_type", "")), str(outcome.get("error_message", ""))
    if etype == "RecordedCallMissing":
        return None, "missing_recorded_response", {"error_message": message}
    observed = {"error_type": etype, "error_message": message}
    if etype == expected["error_type"] and normalize_message(message) == expected["pattern"]:
        return True, "same_failure_condition", observed
    return False, "different_failure", observed


def _run_when_capacity(sandbox, code, fixtures, limits, wait_s=30.0):
    """The host-wide cap is transient: wait a bounded time for a slot, then let the job retry."""
    deadline = time.time() + wait_s
    while True:
        try:
            return sandbox.run(code, fixtures, limits)
        except SandboxBusy:
            if time.time() > deadline:
                raise
            time.sleep(1.0)


def run_reproduction_job(conn, settings, job, request):
    fence = (job["id"], job["lease_owner"], job["lease_epoch"])
    case = conn.execute("SELECT * FROM repro_cases WHERE id=? AND workspace_id=?", (request["case_id"], job["workspace_id"])).fetchone()
    run_id = f"rr_{job['id'][4:]}"
    if case is None or case["harness_id"] is None:
        raise ValueError("case or harness missing")
    harness = conn.execute("SELECT * FROM harnesses WHERE id=?", (case["harness_id"],)).fetchone()
    with tx(conn):
        conn.execute("INSERT OR IGNORE INTO repro_runs(id,workspace_id,case_id,job_id,status,harness_digest,fixtures_digest,created_at) "
                     "VALUES (?,?,?,?, 'running',?,?,?)",
                     (run_id, job["workspace_id"], case["id"], job["id"], harness["code_digest"], case["fixtures_digest"], now_iso()))
    existing = conn.execute("SELECT status FROM repro_runs WHERE id=?", (run_id,)).fetchone()
    if existing["status"] != "running":
        return {"repro_run_id": run_id}  # already finalized by an earlier attempt of this job
    sandbox = get_sandbox(settings)
    expected = json.loads(case["expected_json"])
    fixtures = json.loads(case["fixtures_json"])
    payload = {"schema": "agentfabric.repro/1", "case_id": case["id"], "harness": {"id": harness["id"], "version": harness["version"],
               "digest": harness["code_digest"]}, "fixtures_digest": case["fixtures_digest"], "expected": expected,
               "source_execution_id": case["source_execution_id"]}
    status, error_code, reproduced = "complete", None, None
    try:
        result = _run_when_capacity(sandbox, harness["code"], fixtures, Limits(timeout_s=min(settings.runner_timeout, 60.0)))
        reproduced, reason, observed = judge(expected, result)
        payload.update({"isolation": result.isolation, "attestation": result.attestation, "sandbox": {"exit_code": result.exit_code, "timed_out": result.timed_out,
                        "oom_killed": result.oom_killed, "output_truncated": result.output_truncated, "duration_ms": result.duration_ms,
                        "stdout_tail": result.stdout_tail[-500:], "stderr_tail": result.stderr_tail[-500:]},
                        "probes": (result.payload or {}).get("probes"), "tool_calls": (result.payload or {}).get("tool_calls", []),
                        "verdict": {"reproduced": reproduced, "reason": reason, "observed": observed}})
        image = result.isolation.get("image")
        limits = {k: result.isolation.get(k) for k in ("memory_mb", "pids", "cpus", "timeout_s")}
        if reproduced is None:
            status, error_code = "failed", reason
    except SandboxUnavailable as exc:
        status, error_code, image, limits = "failed", "runner_unavailable", None, {}
        payload["verdict"] = {"reproduced": None, "reason": "runner_unavailable", "observed": {"detail": str(exc)}}
    digest = sha256_json(payload)
    with tx(conn):
        jobs._owned(conn, *fence)
        conn.execute("UPDATE repro_runs SET status=?, image=?, limits_json=?, payload_json=?, reproduced=?, evidence_digest=?, "
                     "error_code=?, completed_at=? WHERE id=? AND status='running'",
                     (status, image, json.dumps(limits), json.dumps(payload, sort_keys=True),
                      None if reproduced is None else int(reproduced), digest, error_code, now_iso(), run_id))
    return {"repro_run_id": run_id}


def run_view(row, with_payload=True):
    view = {"id": row["id"], "case_id": row["case_id"], "status": row["status"], "job_id": row["job_id"],
            "harness_digest": row["harness_digest"], "fixtures_digest": row["fixtures_digest"], "image": row["image"],
            "reproduced": None if row["reproduced"] is None else bool(row["reproduced"]), "error_code": row["error_code"],
            "evidence_digest": row["evidence_digest"], "created_at": row["created_at"], "completed_at": row["completed_at"],
            "trusted": True, "verdict": None, "isolation": None}
    if row["payload_json"]:
        payload = json.loads(row["payload_json"])
        if sha256_json(payload) != row["evidence_digest"]:
            view.update({"trusted": False, "reproduced": None, "error_code": "evidence_corrupt"})
        elif with_payload:
            view.update({"verdict": payload.get("verdict"), "isolation": payload.get("isolation"),
                         "attestation": payload.get("attestation"),
                         "probes": payload.get("probes"), "tool_calls": payload.get("tool_calls"),
                         "sandbox": payload.get("sandbox")})
    return view
