"""The external-runner protocol: authenticated admission, immutable execution facts, and the artifact lifecycle.

Python is the ONLY authoritative state machine. A runner (the separately developed Go Runner included) is a client of this
module. It cannot claim, finish, fail, retry or cancel a job, change a deadline, or mark a business outcome. What it can do,
holding the job's claim:

  admit     pin its incarnation (and an immutable deadline) for this exact (job, lease epoch)
  state     read the authoritative state of its claim (lease, cancellation, deadline)
  facts     append immutable observations about the execution (exit status, resource use, host attestation)
  artifacts register output bundles: intent -> upload -> verified registration, bound to workspace, execution, attempt,
            incarnation, epoch, manifest, size and SHA-256
  dispatch  (``dispatch.py``) take durable effect intents before any external effect

Execution authority. The claim holder receives a token derived from a deployment secret that the runner never sees:
``HMAC-SHA256(secret, workspace | job | worker | epoch)``. Every call presents it (``X-Execution-Token``); a caller that merely
knows ids, even with a valid operator key, is refused. The protocol is DISABLED (503) until ``AGENTFABRIC_EXECUTION_SECRET``
(at least 32 characters) is set. The lease itself is still re-validated on the database clock at every call.
"""
import hashlib
import hmac
import json
import os
import tempfile
from pathlib import Path

from . import artifacts as art
from .db import epoch_sql, for_update, tx
from .jobs import StaleLease, _owned_sql
from .util import new_id, now_iso, sha256_json

MAX_FACTS_BYTES = 16384
KINDS = ("exit", "resource", "attestation", "progress", "log_summary")
ARTIFACT_KINDS = ("run_bundle", "reproduction_bundle", "runner_output")


class ExecError(ValueError):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def token_for(secret, workspace_id, job_id, worker_id, lease_epoch):
    """The execution authority for ONE claim. Issued by the Python worker that owns the claim, never by the runner."""
    msg = f"agentfabric.exec/1|{workspace_id}|{job_id}|{worker_id}|{int(lease_epoch)}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def authorize(conn, secret, workspace_id, presented, job_id, worker_id, lease_epoch, require_lease=True):
    """Authenticate the claim holder and re-validate the lease. Returns the job row. Never raises for a wrong-tenant job in a way
    that distinguishes it from a wrong token."""
    if not secret or len(secret) < 32:
        raise ExecError("execution_authority_unconfigured", "the external-runner protocol is disabled on this deployment", 503)
    expected = token_for(secret, workspace_id, job_id, worker_id, lease_epoch)
    if not presented or not hmac.compare_digest(str(presented), expected):
        raise ExecError("invalid_execution_token", "the execution token does not authorise this claim", 403)
    if not require_lease:
        # Recording what already happened (a completion, a fact) must be possible after the lease was lost: authenticity is
        # still proven, and the record is flagged stale instead of refused.
        job = conn.execute("SELECT * FROM jobs WHERE id=? AND workspace_id=?", (job_id, workspace_id)).fetchone()
        if job is None:
            raise ExecError("invalid_execution_token", "the execution token does not authorise this claim", 403)
        return job
    job = conn.execute("SELECT * FROM jobs WHERE " + _owned_sql(conn) + " AND workspace_id=?", (job_id, worker_id, lease_epoch, workspace_id)).fetchone()
    if job is None:
        raise StaleLease(job_id)
    return job


# ------------------------------------------------------------------------------------------------ admission
def admission_view(row):
    return {"id": row["id"], "job_id": row["job_id"], "job_attempt": row["job_attempt"], "worker_id": row["worker_id"],
            "lease_epoch": row["lease_epoch"], "incarnation": row["incarnation"], "deadline_ts": row["deadline_ts"],
            "admitted_at": row["admitted_at"]}


def admit(conn, workspace_id, job_id, worker_id, lease_epoch, incarnation, deadline_seconds=None, *, default_seconds=3600,
          max_seconds=86400, allow_unbounded=False):
    """Pin the runner incarnation and (once) the deadline for this claim. Idempotent for the same incarnation; a DIFFERENT
    incarnation for the same (job, epoch) is refused: the old one may still be running, and two must never share a claim."""
    if not incarnation or len(incarnation) > 96:
        raise ExecError("invalid_incarnation", "incarnation is required (at most 96 characters)", 422)
    with tx(conn, row=True, key=f"admit:{job_id}"):
        job = conn.execute("SELECT * FROM jobs WHERE " + _owned_sql(conn) + " AND workspace_id=?" + for_update(conn),
                           (job_id, worker_id, lease_epoch, workspace_id)).fetchone()
        if job is None:
            raise StaleLease(job_id)
        if job["cancel_requested_at"]:
            raise ExecError("job_cancelled", "cancellation was requested for this job; do not admit work", 409)
        existing = conn.execute("SELECT * FROM execution_admissions WHERE job_id=? AND lease_epoch=?", (job_id, lease_epoch)).fetchone()
        if existing is not None:
            if existing["incarnation"] != incarnation:
                raise ExecError("incarnation_conflict", "this claim is already admitted to a different runner incarnation", 409)
            return existing
        deadline = None
        if job["deadline_ts"] is not None:
            deadline = job["deadline_ts"]  # an existing job deadline is immutable and wins
        else:
            # Execution is BOUNDED by policy: a hosted runner that asks for no deadline gets the default, and a request above the
            # maximum is refused. Only an explicit local-development opt-in (never accepted in production) allows no deadline.
            if deadline_seconds is None and allow_unbounded:
                seconds = None
            else:
                seconds = default_seconds if deadline_seconds is None else deadline_seconds
                if not 1 <= seconds <= max_seconds:
                    raise ExecError("invalid_deadline", f"deadline_seconds must be between 1 and {max_seconds}", 422)
            if seconds is not None:
                deadline = conn.execute(f"SELECT {epoch_sql(conn)} + ?", (float(seconds),)).fetchone()[0]
                conn.execute("UPDATE jobs SET deadline_ts=? WHERE id=? AND deadline_ts IS NULL", (deadline, job_id))
        admission_id = new_id("adm")
        conn.execute("INSERT INTO execution_admissions(id,workspace_id,job_id,job_attempt,worker_id,lease_epoch,incarnation,deadline_ts,admitted_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?)", (admission_id, workspace_id, job_id, job["attempts"], worker_id, lease_epoch, incarnation,
                                                    deadline, now_iso()))
    return conn.execute("SELECT * FROM execution_admissions WHERE id=?", (admission_id,)).fetchone()


def require_admission(conn, job_id, lease_epoch, incarnation):
    """The expected runner incarnation: calls from any other incarnation are refused."""
    row = conn.execute("SELECT * FROM execution_admissions WHERE job_id=? AND lease_epoch=?", (job_id, lease_epoch)).fetchone()
    if row is None:
        raise ExecError("not_admitted", "this claim has no admitted runner incarnation; call admit first", 409)
    if row["incarnation"] != incarnation:
        raise ExecError("incarnation_mismatch", "the caller is not the admitted runner incarnation for this claim", 403)
    return row


def state(conn, workspace_id, job):
    """The authoritative, read-only view of one claim. The runner stops when ``proceed`` is false."""
    now = conn.execute(f"SELECT {epoch_sql(conn)}").fetchone()[0]
    deadline = job["deadline_ts"]
    admission = conn.execute("SELECT * FROM execution_admissions WHERE job_id=? AND lease_epoch=?", (job["id"], job["lease_epoch"])).fetchone()
    expired = deadline is not None and now > deadline
    return {"job_id": job["id"], "status": job["status"], "lease_epoch": job["lease_epoch"], "lease_valid": True,
            "cancel_requested": bool(job["cancel_requested_at"]), "deadline_ts": deadline, "deadline_exceeded": expired,
            "seconds_to_deadline": None if deadline is None else round(deadline - now, 3),
            "admission": admission_view(admission) if admission else None,
            "proceed": not job["cancel_requested_at"] and not expired}


# ------------------------------------------------------------------------------------------------ facts
def record_facts(conn, workspace_id, job_id, worker_id, lease_epoch, incarnation, kind, facts):
    """Append an immutable observation. Facts are evidence ABOUT the execution; Python derives every business outcome."""
    if kind not in KINDS:
        raise ExecError("invalid_kind", f"kind must be one of {', '.join(KINDS)}", 422)
    text = json.dumps(facts, sort_keys=True)
    if not isinstance(facts, dict) or len(text) > MAX_FACTS_BYTES:
        raise ExecError("invalid_facts", f"facts are an object of at most {MAX_FACTS_BYTES} bytes", 422)
    with tx(conn, row=True):
        admission = require_admission(conn, job_id, lease_epoch, incarnation)
        digest = sha256_json({"kind": kind, "facts": facts})
        existing = conn.execute("SELECT * FROM execution_facts WHERE admission_id=? AND kind=? AND facts_digest=?",
                                (admission["id"], kind, digest)).fetchone()
        if existing is not None:
            return existing, False
        fid = new_id("fct")
        conn.execute("INSERT INTO execution_facts(id,workspace_id,job_id,admission_id,incarnation,kind,facts_json,facts_digest,recorded_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?)", (fid, workspace_id, job_id, admission["id"], incarnation, kind, text, digest, now_iso()))
    return conn.execute("SELECT * FROM execution_facts WHERE id=?", (fid,)).fetchone(), True


def facts_view(row):
    """Authenticated is not verified: the caller proved it holds the claim, not that what it reports is true. A 'attestation' fact
    is the RUNNER's claim; host-observed attestation exists only where the controller itself reads the container (sandbox.attest)
    and is never accepted from a runner. Nothing in release assurance reads these rows."""
    return {"id": row["id"], "job_id": row["job_id"], "admission_id": row["admission_id"], "incarnation": row["incarnation"],
            "kind": row["kind"], "facts": json.loads(row["facts_json"]), "facts_digest": row["facts_digest"], "recorded_at": row["recorded_at"],
            "provenance": "runner_reported", "independently_verified": False, "attested": False}


# ------------------------------------------------------------------------------------------------ artifacts
def intent_view(row):
    return {"id": row["id"], "job_id": row["job_id"], "admission_id": row["admission_id"], "job_attempt": row["job_attempt"],
            "lease_epoch": row["lease_epoch"], "incarnation": row["incarnation"], "kind": row["kind"], "sha256": row["sha256"],
            "size": row["size"], "manifest": json.loads(row["manifest_json"]), "status": row["status"],
            "reject_reason": row["reject_reason"], "created_at": row["created_at"], "registered_at": row["registered_at"],
            "store_key": f"{row['workspace_id']}/sha256/{row['sha256']}"}


def artifact_view(row):
    return {"id": row["id"], "intent_id": row["intent_id"], "job_id": row["job_id"], "job_attempt": row["job_attempt"],
            "lease_epoch": row["lease_epoch"], "incarnation": row["incarnation"], "kind": row["kind"], "sha256": row["sha256"],
            "size": row["size"], "manifest": json.loads(row["manifest_json"]), "registered_at": row["registered_at"],
            # Registration proves the BYTES are what was announced (hash, size, manifest, safe extraction). It says nothing about
            # whether their content is true or whether the work succeeded.
            "provenance": "runner_published", "integrity_verified": True, "business_outcome_verified": False}


def _deadline_passed(conn, job_id):
    row = conn.execute("SELECT deadline_ts FROM jobs WHERE id=?", (job_id,)).fetchone()
    return bool(row and row["deadline_ts"] is not None and conn.execute(f"SELECT {epoch_sql(conn)} > ?", (row["deadline_ts"],)).fetchone()[0])


def require_publication_open(conn, job_id):
    row = conn.execute("SELECT cancel_requested_at FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row and row["cancel_requested_at"]:
        raise ExecError("job_cancelled", "publication is closed after cancellation", 409)
    if _deadline_passed(conn, job_id):
        raise ExecError("deadline_exceeded", "the immutable execution deadline has passed; publication is incomplete", 409)


def _check_manifest(manifest, size, max_bytes):
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, list) or not 1 <= len(files) <= art.MAX_FILES:
        raise ExecError("invalid_manifest", f"manifest.files is a list of 1 to {art.MAX_FILES} entries", 422)
    for entry in files:
        if (not isinstance(entry, dict) or set(entry) != {"path", "size", "sha256"} or not isinstance(entry["path"], str)
                or entry["path"].startswith("/") or ".." in Path(entry["path"]).parts or not isinstance(entry["size"], int)
                or entry["size"] < 0 or not isinstance(entry["sha256"], str) or len(entry["sha256"]) != 64):
            raise ExecError("invalid_manifest", "each manifest entry is exactly {path, size, sha256} with a safe relative path", 422)
    if len({e["path"] for e in files}) != len(files):
        raise ExecError("invalid_manifest", "manifest paths must be unique", 422)
    if not 1 <= size <= max_bytes:
        raise ExecError("invalid_size", f"size must be between 1 and {max_bytes} bytes", 422)


def create_intent(conn, workspace_id, job_id, worker_id, lease_epoch, incarnation, kind, sha256, size, manifest, max_bytes):
    """Announce an artifact BEFORE its bytes exist anywhere. Idempotent per (execution, content)."""
    if kind not in ARTIFACT_KINDS:
        raise ExecError("invalid_kind", f"kind must be one of {', '.join(ARTIFACT_KINDS)}", 422)
    try:
        art._check_sha(sha256)
    except ValueError:
        raise ExecError("invalid_sha256", "sha256 must be 64 lowercase hex characters", 422) from None
    _check_manifest(manifest, size, max_bytes)
    if _deadline_passed(conn, job_id):
        raise ExecError("deadline_exceeded", "the job's execution deadline has passed; its output can no longer be announced", 409)
    with tx(conn, row=True, key=f"artifact:{job_id}"):
        admission = require_admission(conn, job_id, lease_epoch, incarnation)
        existing = conn.execute("SELECT * FROM artifact_intents WHERE workspace_id=? AND job_id=? AND admission_id=? AND sha256=?",
                                (workspace_id, job_id, admission["id"], sha256)).fetchone()
        if existing is not None:
            if existing["size"] != size or json.loads(existing["manifest_json"]) != manifest or existing["kind"] != kind:
                raise ExecError("intent_conflict", "this content was already announced with a different size, kind or manifest", 409)
            return existing
        iid = new_id("ain")
        conn.execute("INSERT INTO artifact_intents(id,workspace_id,job_id,admission_id,job_attempt,worker_id,lease_epoch,incarnation,kind,sha256,size,"
                     "manifest_json,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pending',?)",
                     (iid, workspace_id, job_id, admission["id"], admission["job_attempt"], worker_id, lease_epoch, incarnation, kind, sha256, size,
                      json.dumps(manifest, sort_keys=True), now_iso()))
    return conn.execute("SELECT * FROM artifact_intents WHERE id=?", (iid,)).fetchone()


def get_intent(conn, workspace_id, intent_id):
    row = conn.execute("SELECT * FROM artifact_intents WHERE id=? AND workspace_id=?", (intent_id, workspace_id)).fetchone()
    if row is None:
        raise ExecError("not_found", "artifact intent not found", 404)
    return row


def bind_check(intent, job_id, worker_id, lease_epoch, incarnation):
    if (intent["job_id"], intent["worker_id"], intent["lease_epoch"], intent["incarnation"]) != (job_id, worker_id, lease_epoch, incarnation):
        raise ExecError("not_the_publisher", "only the admitted runner incarnation that announced this artifact may publish it", 403)


def store_content(files, intent, source_path):
    """Publish the uploaded bytes under their content address after verifying them against the announcement."""
    size = os.path.getsize(source_path)
    if size != intent["size"] or art.sha256_file(source_path) != intent["sha256"]:
        raise ExecError("content_mismatch", "the uploaded bytes do not match the announced size and SHA-256", 422)
    files.store.put(intent["workspace_id"], source_path, intent["sha256"])


class _ManifestMismatch(Exception):
    pass


def _object_lock(workspace_id, sha):
    return f"obj:{workspace_id}:{sha}"


def _reject(conn, files, intent, reason, delete_bytes):
    """Reject an intent. A content-addressed object may be shared by many executions, so it is deleted ONLY when its bytes are bad AND
    nothing else registered or announced references it, decided under the lock registration takes before it records a reference."""
    with tx(conn, row=True, key=_object_lock(intent["workspace_id"], intent["sha256"])):
        conn.execute("UPDATE artifact_intents SET status='rejected', reject_reason=? WHERE id=? AND status='pending'", (reason[:200], intent["id"]))
        if not delete_bytes:
            return
        shared = conn.execute("SELECT 1 FROM registered_artifacts WHERE workspace_id=? AND sha256=?", (intent["workspace_id"], intent["sha256"])).fetchone() \
            or conn.execute("SELECT 1 FROM artifact_intents WHERE workspace_id=? AND sha256=? AND id<>? AND status IN ('pending','registered')",
                            (intent["workspace_id"], intent["sha256"], intent["id"])).fetchone()
        if not shared:
            files.store.delete(intent["workspace_id"], intent["sha256"])


def register(conn, files, intent_id, workspace_id, job_id, worker_id, lease_epoch, incarnation):
    """Verify the STORED bytes, then register in one fenced transaction.

    Duplicate registration returns the existing record. Missing bytes leave the intent pending (an interrupted publication can
    be completed later). Corrupt bytes reject the intent and remove the bad object. A lost claim, or a different incarnation,
    registers nothing."""
    intent = get_intent(conn, workspace_id, intent_id)
    bind_check(intent, job_id, worker_id, lease_epoch, incarnation)
    if intent["status"] == "registered":
        return conn.execute("SELECT * FROM registered_artifacts WHERE intent_id=?", (intent_id,)).fetchone()
    if intent["status"] == "rejected":
        raise ExecError("intent_rejected", f"this intent was rejected: {intent['reject_reason']}", 409)
    if _deadline_passed(conn, job_id):
        raise ExecError("deadline_exceeded", "the job's execution deadline has passed; its output can no longer be registered", 409)
    try:
        with tempfile.TemporaryDirectory(dir=files.settings.data_dir) as scratch:
            bundle = Path(scratch) / "bundle"
            files.store.get_to(workspace_id, intent["sha256"], bundle)  # re-hashes while reading
            if os.path.getsize(bundle) != intent["size"]:
                raise art.ArtifactCorrupt("stored size differs from the announced size")
            tree = Path(scratch) / "tree"
            tree.mkdir()
            manifest = art.unpack(bundle, tree)  # safe extraction, every file re-hashed against the bundle's own manifest
            if sorted(manifest["files"], key=lambda e: e["path"]) != sorted(json.loads(intent["manifest_json"])["files"], key=lambda e: e["path"]):
                raise _ManifestMismatch("the bundle's manifest differs from the announced manifest")
    except art.ArtifactMissing:
        raise ExecError("artifact_missing", "the bytes are not in the store yet; publication was interrupted or not started", 409) from None
    except _ManifestMismatch as exc:
        # The BYTES are intact (they hash to the announced digest); only this announcement was wrong. Reject the announcement and
        # leave the object alone: another execution may have registered the very same content.
        _reject(conn, files, intent, str(exc), delete_bytes=False)
        raise ExecError("manifest_mismatch", str(exc), 422) from None
    except (art.ArtifactCorrupt, art.ArtifactUnsafe) as exc:
        _reject(conn, files, intent, str(exc), delete_bytes=True)
        raise ExecError("artifact_corrupt", f"the stored bytes failed verification: {exc}", 422) from None
    with tx(conn, row=True, key=_object_lock(workspace_id, intent["sha256"])):  # the same lock a rejection takes before deleting
        job = conn.execute("SELECT 1 FROM jobs WHERE " + _owned_sql(conn) + for_update(conn), (job_id, worker_id, lease_epoch)).fetchone()
        if job is None:
            raise StaleLease(job_id)  # an owner that lost the claim cannot make its output authoritative
        if not files.store.exists(workspace_id, intent["sha256"]):
            raise ExecError("artifact_missing", "the bytes disappeared before registration; publish again", 409)
        require_publication_open(conn, job_id)  # Last check after all storage I/O, under the job-row fence.
        existing = conn.execute("SELECT * FROM registered_artifacts WHERE intent_id=?", (intent_id,)).fetchone()
        if existing is None:
            aid = new_id("art")
            conn.execute("INSERT INTO registered_artifacts(id,intent_id,workspace_id,job_id,admission_id,job_attempt,lease_epoch,incarnation,kind,sha256,size,"
                         "manifest_json,registered_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (aid, intent_id, workspace_id, job_id, intent["admission_id"], intent["job_attempt"], lease_epoch, incarnation, intent["kind"],
                          intent["sha256"], intent["size"], intent["manifest_json"], now_iso()))
            conn.execute("UPDATE artifact_intents SET status='registered', registered_at=? WHERE id=?", (now_iso(), intent_id))
    return conn.execute("SELECT * FROM registered_artifacts WHERE intent_id=?", (intent_id,)).fetchone()
