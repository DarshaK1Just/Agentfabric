"""Durable job queue: idempotent admission, fenced leases, bounded retries.

A job is a *request to execute*, not an execution record. Execution truth stays
in the journal and the verified evidence. Lease epochs fence stale workers: a
worker whose lease expired and was reassigned can no longer complete the job.
"""

import json
import time

from .db import tx
from .util import new_id, now_iso, sha256_json


class IdempotencyConflict(Exception):
    """The same idempotency key was reused with a different request."""


class StaleLease(Exception):
    """This worker no longer owns the job (lease expired and was reassigned)."""


def submit(conn, workspace_id, kind, request, idempotency_key, max_attempts=3):
    """Insert a job once per ``(workspace, idempotency_key)``. Returns ``(job_row, created)``."""
    request_hash = sha256_json({"kind": kind, "request": request})
    with tx(conn):
        existing = conn.execute("SELECT * FROM jobs WHERE workspace_id=? AND idempotency_key=?",
                                (workspace_id, idempotency_key)).fetchone()
        if existing is not None:
            if existing["request_hash"] != request_hash:
                raise IdempotencyConflict(idempotency_key)
            return existing, False
        job_id = new_id("job")
        stamp = now_iso()
        conn.execute(
            "INSERT INTO jobs(id,workspace_id,kind,idempotency_key,request_hash,request_json,status,"
            "attempts,max_attempts,created_at,updated_at) VALUES (?,?,?,?,?,?,'queued',0,?,?,?)",
            (job_id, workspace_id, kind, idempotency_key, request_hash, json.dumps(request, sort_keys=True),
             max_attempts, stamp, stamp))
    return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone(), True


def get(conn, workspace_id, job_id):
    return conn.execute("SELECT * FROM jobs WHERE id=? AND workspace_id=?", (job_id, workspace_id)).fetchone()


def expire_leases(conn, now=None):
    """Requeue (or kill, once attempts are exhausted) jobs whose lease lapsed. Caller holds a tx."""
    now = time.time() if now is None else now
    stamp = now_iso()
    conn.execute(
        "UPDATE jobs SET status='dead', error_code='lease_expired_attempts_exhausted', lease_owner=NULL, "
        "updated_at=?, finished_at=? WHERE status='running' AND lease_expires_ts < ? AND attempts >= max_attempts",
        (stamp, stamp, now))
    conn.execute(
        "UPDATE jobs SET status='queued', lease_owner=NULL, updated_at=? "
        "WHERE status='running' AND lease_expires_ts < ? AND attempts < max_attempts", (stamp, now))
    _fail_orphans(conn, stamp)


def _fail_orphans(conn, stamp):
    conn.execute(
        "UPDATE runs SET execution_status='abandoned', completed_at=? WHERE completed_at IS NULL AND job_id IN "
        "(SELECT id FROM jobs WHERE status IN ('dead','failed'))", (stamp,))
    conn.execute(
        "UPDATE evaluations SET status='failed', completed_at=? WHERE status='running' AND job_id IN "
        "(SELECT id FROM jobs WHERE status IN ('dead','failed'))", (stamp,))


def claim(conn, worker_id, lease_seconds):
    with tx(conn):
        expire_leases(conn)
        row = conn.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created_at, id LIMIT 1").fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE jobs SET status='running', attempts=attempts+1, lease_owner=?, lease_epoch=lease_epoch+1, "
            "lease_expires_ts=?, updated_at=? WHERE id=? AND status='queued'",
            (worker_id, time.time() + lease_seconds, now_iso(), row["id"]))
    return conn.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()


def _owned(conn, job_id, worker_id, epoch):
    row = conn.execute("SELECT lease_owner,lease_epoch,status FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None or row["lease_owner"] != worker_id or row["lease_epoch"] != epoch or row["status"] != "running":
        raise StaleLease(job_id)


def renew(conn, job_id, worker_id, epoch, lease_seconds):
    with tx(conn):
        _owned(conn, job_id, worker_id, epoch)
        conn.execute("UPDATE jobs SET lease_expires_ts=?, updated_at=? WHERE id=?",
                     (time.time() + lease_seconds, now_iso(), job_id))


def finish_ok(conn, job_id, worker_id, epoch, result):
    with tx(conn):
        _owned(conn, job_id, worker_id, epoch)
        stamp = now_iso()
        conn.execute("UPDATE jobs SET status='succeeded', result_json=?, lease_owner=NULL, updated_at=?, "
                     "finished_at=? WHERE id=?", (json.dumps(result, sort_keys=True), stamp, stamp, job_id))


def finish_error(conn, job_id, worker_id, epoch, error_code, *, retryable):
    """Retryable infra errors requeue until attempts are exhausted; logic errors fail immediately."""
    with tx(conn):
        _owned(conn, job_id, worker_id, epoch)
        row = conn.execute("SELECT attempts,max_attempts FROM jobs WHERE id=?", (job_id,)).fetchone()
        stamp = now_iso()
        if retryable and row["attempts"] < row["max_attempts"]:
            conn.execute("UPDATE jobs SET status='queued', error_code=?, lease_owner=NULL, updated_at=? WHERE id=?",
                         (error_code, stamp, job_id))
            return "queued"
        status = "dead" if retryable else "failed"
        conn.execute("UPDATE jobs SET status=?, error_code=?, lease_owner=NULL, updated_at=?, finished_at=? WHERE id=?",
                     (status, error_code, stamp, stamp, job_id))
        _fail_orphans(conn, stamp)
        return status


def public(row):
    """JSON-safe job view. Never exposes lease internals or idempotency keys."""
    return {
        "id": row["id"], "kind": row["kind"], "status": row["status"], "attempts": row["attempts"],
        "max_attempts": row["max_attempts"], "error_code": row["error_code"],
        "request": json.loads(row["request_json"]),
        "result": json.loads(row["result_json"]) if row["result_json"] else None,
        "created_at": row["created_at"], "updated_at": row["updated_at"], "finished_at": row["finished_at"],
    }
