"""Durable job queue: idempotent admission, fenced leases, bounded retries.

A job is a *request to execute*, not an execution record. Execution truth stays
in the journal and the verified evidence. Lease epochs fence stale workers: a
worker whose lease expired and was reassigned can no longer complete the job.
"""

import json
import logging
import threading
import time

from .db import epoch_sql, for_update, is_postgres, tx
from .util import new_id, now_iso, sha256_json


class IdempotencyConflict(Exception):
    """The same idempotency key was reused with a different request."""


class StaleLease(Exception):
    """This worker no longer owns the job (lease expired and was reassigned)."""


class QueueFull(Exception):
    """Backpressure: the workspace already has the maximum number of queued or running jobs."""


def submit(conn, workspace_id, kind, request, idempotency_key, max_attempts=3, max_active=None):
    """Insert a job once per ``(workspace, idempotency_key)``. Returns ``(job_row, created)``.
    A replay of an existing job is always answered; only NEW work is refused when the queue is full.
    Admission is serialised per workspace (the quota check and the insert must be atomic), not globally."""
    request_hash = sha256_json({"kind": kind, "request": request})
    with tx(conn, key="admit:" + workspace_id):
        existing = conn.execute("SELECT * FROM jobs WHERE workspace_id=? AND idempotency_key=?",
                                (workspace_id, idempotency_key)).fetchone()
        if existing is not None:
            if existing["request_hash"] != request_hash:
                raise IdempotencyConflict(idempotency_key)
            return existing, False
        if max_active is not None:
            active = conn.execute("SELECT COUNT(*) FROM jobs WHERE workspace_id=? AND status IN ('queued','running')",
                                  (workspace_id,)).fetchone()[0]
            if active >= max_active:
                raise QueueFull(workspace_id)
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
    """Requeue (or kill, once attempts are exhausted) jobs whose lease lapsed, judged by the DATABASE clock unless an
    explicit ``now`` is given (tests). Each statement is conditional, so concurrent callers cannot double-apply it."""
    now_sql, args = (epoch_sql(conn), ()) if now is None else ("?", (now,))
    stamp = now_iso()
    conn.execute(
        "UPDATE jobs SET status='dead', error_code='lease_expired_attempts_exhausted', lease_owner=NULL, "
        f"updated_at=?, finished_at=? WHERE status='running' AND lease_expires_ts < {now_sql} AND attempts >= max_attempts",
        (stamp, stamp) + args)
    conn.execute(
        "UPDATE jobs SET status='queued', lease_owner=NULL, updated_at=? "
        f"WHERE status='running' AND lease_expires_ts < {now_sql} AND attempts < max_attempts", (stamp,) + args)
    _fail_orphans(conn, stamp)


def _fail_orphans(conn, stamp):
    conn.execute(
        "UPDATE runs SET execution_status='abandoned', completed_at=? WHERE completed_at IS NULL AND job_id IN "
        "(SELECT id FROM jobs WHERE status IN ('dead','failed'))", (stamp,))
    conn.execute(
        "UPDATE evaluations SET status='failed', completed_at=? WHERE status='running' AND job_id IN "
        "(SELECT id FROM jobs WHERE status IN ('dead','failed'))", (stamp,))


# Fair admission: the next job comes from the workspace with the fewest running jobs, oldest first, so one tenant's
# backlog cannot starve another's.
_NEXT_QUEUED = ("SELECT j.id FROM jobs j WHERE j.status='queued' ORDER BY "
                "(SELECT COUNT(*) FROM jobs r WHERE r.workspace_id=j.workspace_id AND r.status='running'), "
                "j.created_at, j.id LIMIT 1")


def claim(conn, worker_id, lease_seconds):
    """Atomically take one queued job. PostgreSQL: one statement with ``FOR UPDATE SKIP LOCKED`` inside a row
    transaction, so concurrent workers never block on or double-take a job. SQLite: serialised write transaction."""
    now_sql = epoch_sql(conn)
    set_clause = ("status='running', attempts=attempts+1, lease_owner=?, lease_epoch=lease_epoch+1, "
                  f"lease_expires_ts={now_sql}+?, updated_at=?")
    with tx(conn, row=True):
        expire_leases(conn)
        if is_postgres(conn):
            row = conn.execute(f"UPDATE jobs SET {set_clause} WHERE id=({_NEXT_QUEUED} FOR UPDATE SKIP LOCKED) "
                               "AND status='queued' RETURNING *", (worker_id, lease_seconds, now_iso())).fetchone()
            return row
        picked = conn.execute(_NEXT_QUEUED).fetchone()
        if picked is None:
            return None
        conn.execute(f"UPDATE jobs SET {set_clause} WHERE id=? AND status='queued'",
                     (worker_id, lease_seconds, now_iso(), picked["id"]))
    return conn.execute("SELECT * FROM jobs WHERE id=?", (picked["id"],)).fetchone()


_OWNED = ("id=? AND lease_owner=? AND lease_epoch=? AND status='running' AND lease_expires_ts >= {now}")


def _owned_sql(conn):
    return _OWNED.format(now=epoch_sql(conn))


def _owned(conn, job_id, worker_id, epoch):
    """Fence for writes made on behalf of a job (run completion, evidence). Call inside the writing transaction: on
    PostgreSQL the job row is locked until it ends, so ownership cannot change between this check and the write."""
    row = conn.execute("SELECT 1 FROM jobs WHERE " + _owned_sql(conn) + for_update(conn), (job_id, worker_id, epoch)).fetchone()
    if row is None:
        raise StaleLease(job_id)


def renew(conn, job_id, worker_id, epoch, lease_seconds):
    """Extend the lease only if this exact claim still owns an UNEXPIRED lease (conditional update, one statement)."""
    with tx(conn, row=True):
        changed = conn.execute(f"UPDATE jobs SET lease_expires_ts={epoch_sql(conn)}+?, updated_at=? WHERE " + _owned_sql(conn),
                               (lease_seconds, now_iso(), job_id, worker_id, epoch)).rowcount
        if changed != 1:
            raise StaleLease(job_id)


def finish_ok(conn, job_id, worker_id, epoch, result):
    with tx(conn, row=True):
        stamp = now_iso()
        changed = conn.execute(
            "UPDATE jobs SET status='succeeded', result_json=?, lease_owner=NULL, updated_at=?, finished_at=? WHERE "
            + _owned_sql(conn), (json.dumps(result, sort_keys=True), stamp, stamp, job_id, worker_id, epoch)).rowcount
        if changed != 1:
            raise StaleLease(job_id)


def finish_error(conn, job_id, worker_id, epoch, error_code, *, retryable):
    """Retryable infra errors requeue until attempts are exhausted; logic errors fail immediately.
    Only the current, unexpired owner may record an outcome."""
    with tx(conn, row=True):
        row = conn.execute("SELECT attempts,max_attempts FROM jobs WHERE " + _owned_sql(conn) + for_update(conn),
                           (job_id, worker_id, epoch)).fetchone()
        if row is None:
            raise StaleLease(job_id)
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


def set_deadline(conn, job_id, deadline_ts):
    """Persist the job's execution deadline ONCE (epoch seconds, database clock units). It can never be changed or extended:
    returns False when one is already set. Executors cannot hand themselves more time."""
    with tx(conn, row=True):
        return conn.execute("UPDATE jobs SET deadline_ts=? WHERE id=? AND deadline_ts IS NULL", (deadline_ts, job_id)).rowcount == 1


class DispatchRefused(BaseException):
    """The job's lease is lost: a mediated dispatch was refused BEFORE reaching any provider.

    A BaseException on purpose: the runtime's handlers catch ``Exception`` and would record the refusal as a step
    outcome and carry on; this must unwind the whole execution instead. It never claims to undo anything: effects
    dispatched before the lease was lost stand and are reconciled from the journal and provider evidence."""


def assert_owner(conn, job_id, worker_id, epoch):
    """Dispatch fence: raise DispatchRefused unless this exact claim still owns an unexpired lease."""
    if job_id in _LOST:
        raise DispatchRefused(job_id)
    row = conn.execute("SELECT 1 FROM jobs WHERE " + _owned_sql(conn), (job_id, worker_id, epoch)).fetchone()
    if row is None:
        raise DispatchRefused(job_id)


class JobCancelled(Exception):
    """Raised inside a running job at a safe boundary when cancellation was requested."""


class NotCancellable(Exception):
    pass


def cancel(conn, workspace_id, job_id):
    """Cancel a job. Returns ``(outcome, row)`` with outcome ``cancelled`` (never started), ``cancel_requested``
    (running: honoured at the next safe boundary; effects already dispatched are NOT rolled back) or
    ``already_requested``. Raises NotCancellable for a finished job and LookupError when unknown.
    The row is locked for the decision, and the queued->cancelled change is conditional on it still being queued."""
    with tx(conn, row=True):
        row = conn.execute("SELECT * FROM jobs WHERE id=? AND workspace_id=?" + for_update(conn),
                           (job_id, workspace_id)).fetchone()
        if row is None:
            raise LookupError(job_id)
        stamp = now_iso()
        if row["status"] == "queued":
            conn.execute("UPDATE jobs SET status='failed', error_code='cancelled', cancel_requested_at=?, updated_at=?, "
                         "finished_at=? WHERE id=? AND status='queued'", (stamp, stamp, stamp, job_id))
            outcome = "cancelled"
        elif row["status"] == "running":
            if row["cancel_requested_at"]:
                return "already_requested", row
            conn.execute("UPDATE jobs SET cancel_requested_at=?, updated_at=? WHERE id=? AND status='running'", (stamp, stamp, job_id))
            outcome = "cancel_requested"
        else:
            raise NotCancellable(row["status"])
        _fail_orphans(conn, stamp)
    return outcome, get(conn, workspace_id, job_id)


_LOST = set()  # job ids whose lease this process lost (see LeaseKeeper); read at every safe boundary


def check_cancel(conn, job_id):
    """Called by runners at safe boundaries (before starting a unit of work). Raises StaleLease when this process
    has lost the lease (so no further effect is dispatched under it) and JobCancelled on a cancel request."""
    if job_id in _LOST:
        raise StaleLease(job_id)
    flag = conn.execute("SELECT cancel_requested_at FROM jobs WHERE id=?", (job_id,)).fetchone()
    if flag is not None and flag["cancel_requested_at"]:
        raise JobCancelled(job_id)


class LeaseKeeper:
    """Keeps a claimed job's lease alive for its whole execution, whatever its kind, on its OWN connection.

    Renewal runs every ``lease_seconds / 3``. A StaleLease (expired or reassigned) marks the job lost at once; so does
    going a full lease period without one successful renewal (the database would have expired it by then). Lost jobs
    stop at the next safe boundary via ``check_cancel`` and cannot record an outcome (conditional ownership updates)."""

    def __init__(self, connect, job, worker_id, lease_seconds, on_renew=None):
        self.connect, self.job_id, self.epoch = connect, job["id"], job["lease_epoch"]
        self.worker_id, self.lease_seconds, self.on_renew = worker_id, lease_seconds, on_renew
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"lease-{self.job_id}", daemon=True)
        self.lost = False

    def __enter__(self):
        _LOST.discard(self.job_id)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(self.lease_seconds)
        _LOST.discard(self.job_id)
        return False

    def _mark_lost(self):
        self.lost = True
        _LOST.add(self.job_id)

    def _run(self):
        conn = None
        last_ok = time.monotonic()
        try:
            while not self._stop.wait(self.lease_seconds / 3):
                try:
                    conn = conn or self.connect()
                    renew(conn, self.job_id, self.worker_id, self.epoch, self.lease_seconds)
                    if self.on_renew:
                        self.on_renew(conn)
                    last_ok = time.monotonic()
                except StaleLease:
                    self._mark_lost()
                    return
                except Exception as exc:  # transient database trouble: retry until the lease would have lapsed
                    logging.getLogger(__name__).warning("lease renewal failed: %s", type(exc).__name__)
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                    if time.monotonic() - last_ok >= self.lease_seconds:
                        self._mark_lost()
                        return
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


def public(row):
    """JSON-safe job view. Never exposes lease internals or idempotency keys."""
    return {
        "id": row["id"], "kind": row["kind"], "status": row["status"], "attempts": row["attempts"],
        "max_attempts": row["max_attempts"], "error_code": row["error_code"],
        "request": json.loads(row["request_json"]),
        "result": json.loads(row["result_json"]) if row["result_json"] else None,
        "cancel_requested": bool(row["cancel_requested_at"]),
        "created_at": row["created_at"], "updated_at": row["updated_at"], "finished_at": row["finished_at"],
    }
