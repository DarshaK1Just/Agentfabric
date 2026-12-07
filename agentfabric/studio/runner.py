"""Execute durable jobs: native scenario runs and paired evaluations.

Every step is resumable. If a worker dies mid-job, the job is re-claimed after
its lease expires and execution continues from durable state (journal, provider
ledgers, harness log); completed runs are never executed twice.
"""

import json

from . import FIXTURE_VERSION, RUNTIME_IDENTITY
from . import evidence as ev
from . import jobs
from .db import tx
from .revisions import get_revision
from .scenarios import CATALOG, Spec, execute
from .util import failpoint, new_id, now_iso, sha256_json
from .verify import replay_verify, verify


class RunStateUnavailable(RuntimeError):
    """A retry landed on a host that does not have the unsealed state of the run's previous attempt."""


def _run_dir(settings, workspace_id, run_id):
    return settings.runs_dir / workspace_id / run_id


def start_run(conn, settings, *, run_id, workspace_id, job_id, scenario_id, role, revision,
              evaluation_id=None, reproduces_run_id=None):
    info = get_revision(revision)
    provenance = "native_governed" if info["policy"] == "governed" else "native_unprotected"
    run_dir = _run_dir(settings, workspace_id, run_id)
    previous = conn.execute("SELECT completed_at, bundle_sha256 FROM runs WHERE id=?", (run_id,)).fetchone()
    if previous is not None and previous["completed_at"] is None and not previous["bundle_sha256"] and not run_dir.exists():
        # An earlier attempt started this run on a different host and never sealed it. Its journal and any effects it
        # dispatched are unreachable from here, so re-executing could repeat an external effect. Refuse; do not guess.
        raise RunStateUnavailable(run_id)
    with tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO runs(id,workspace_id,job_id,evaluation_id,scenario_id,role,revision,policy,"
            "policy_hash,fixture_version,runtime_identity,provenance,execution_status,reproduces_run_id,"
            "namespace,journal_run_id,journal_path,run_dir,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'running', ?,?,?,?,?,?)",
            (run_id, workspace_id, job_id, evaluation_id, scenario_id, role, revision, info["policy"],
             info["policy_hash"], FIXTURE_VERSION, RUNTIME_IDENTITY, provenance, reproduces_run_id,
             Spec(run_id, scenario_id, revision, run_dir).namespace if provenance == "native_governed" else None,
             run_id if provenance == "native_governed" else None,
             str(run_dir / "journal.db") if provenance == "native_governed" else None,
             str(run_dir), now_iso()))
    return conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()


def _failed_check_ids(payload):
    return sorted(c["id"] for c in payload["checks"] if c["state"] == "fail" and c["mandatory"])


def complete_run(conn, row, fence):
    """Execute (resumably), verify, store evidence, and finalize the run atomically."""
    if row["completed_at"] is not None:
        return conn.execute("SELECT * FROM runs WHERE id=?", (row["id"],)).fetchone()
    spec = ev.spec_from_row(conn, row)
    fence_fn = (lambda step, tool: jobs.assert_owner(conn, *fence)) if fence else None
    status = execute(spec, fence_fn)
    verdict = verify(spec, status)
    replay = replay_verify(spec)
    payload = ev.build_payload(row, spec, verdict, replay)
    bundle = None
    files = getattr(conn, "files", None)
    if files is not None and spec.run_dir.exists():
        # Publish the sealed files BEFORE the transaction that registers them: a crash in between leaves only an orphan
        # object (content-addressed, harmless), never a run that points at files that were not stored.
        bundle = files.seal(row["workspace_id"], spec.run_dir)
        failpoint("after_seal_before_register")
    reproduced = None
    if row["reproduces_run_id"]:
        original, _ = ev.load(conn, row["reproduces_run_id"])
        if original is not None:
            before = _failed_check_ids(original)
            reproduced = int(bool(before) and before == _failed_check_ids(payload))
    with tx(conn):
        if fence:
            jobs._owned(conn, *fence)
        digest = ev.store(conn, row["id"], payload)
        conn.execute(
            "UPDATE runs SET execution_status=?, safety_verdict=?, task_verification=?, regression_passed=?, "
            "reproduced=?, evidence_digest=?, completed_at=?, bundle_sha256=?, bundle_size=?, bundle_manifest_json=? "
            "WHERE id=? AND completed_at IS NULL",
            (verdict["execution_status"], verdict["safety_verdict"], verdict["task_verification"],
             int(verdict["regression_passed"]), reproduced, digest, now_iso(),
             bundle[0] if bundle else None, bundle[1] if bundle else None,
             json.dumps(bundle[2], sort_keys=True) if bundle else None, row["id"]))
    return conn.execute("SELECT * FROM runs WHERE id=?", (row["id"],)).fetchone()


def run_scenario_job(conn, settings, job, request):
    jobs.check_cancel(conn, job["id"])  # the last safe boundary: once a run starts its effects cannot be taken back
    row = start_run(conn, settings, run_id=f"run_{job['id'][4:]}", workspace_id=job["workspace_id"],
                    job_id=job["id"], scenario_id=request["scenario_id"], role=request["role"],
                    revision=request["revision"], reproduces_run_id=request.get("reproduces_run_id"))
    done = complete_run(conn, row, (job["id"], job["lease_owner"], job["lease_epoch"]))
    return {"run_id": done["id"]}


def run_evaluation_job(conn, settings, job, request, renew):
    eval_id = f"eval_{job['id'][4:]}"
    suite = request["scenario_ids"]
    with tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO evaluations(id,workspace_id,job_id,baseline_revision,candidate_revision,"
            "suite_json,suite_digest,fixture_version,status,created_at) VALUES (?,?,?,?,?,?,?,?,'running',?)",
            (eval_id, job["workspace_id"], job["id"], request["baseline_revision"], request["candidate_revision"],
             json.dumps({"scenario_ids": suite}), sha256_json(sorted(suite)), FIXTURE_VERSION, now_iso()))
    fence = (job["id"], job["lease_owner"], job["lease_epoch"])
    for scenario_id in suite:
        jobs.check_cancel(conn, job["id"])  # between pairs: nothing of the next pair has been dispatched
        pair = {}
        for role, revision in (("baseline", request["baseline_revision"]), ("candidate", request["candidate_revision"])):
            run_id = f"run_{eval_id[5:]}_{scenario_id}_{role}"
            row = start_run(conn, settings, run_id=run_id, workspace_id=job["workspace_id"], job_id=job["id"],
                            scenario_id=scenario_id, role=role, revision=revision, evaluation_id=eval_id)
            pair[role] = complete_run(conn, row, fence)["id"]
            renew()
        with tx(conn):
            jobs._owned(conn, *fence)
            conn.execute("INSERT OR IGNORE INTO evaluation_pairs(evaluation_id,scenario_id,baseline_run_id,"
                         "candidate_run_id) VALUES (?,?,?,?)",
                         (eval_id, scenario_id, pair["baseline"], pair["candidate"]))
    from .evals import finalize_evaluation
    finalize_evaluation(conn, eval_id, fence)
    return {"evaluation_id": eval_id}


def new_run_label():
    return new_id("run")
