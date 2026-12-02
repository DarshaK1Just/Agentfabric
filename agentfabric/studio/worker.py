"""Worker process: claims durable jobs and executes real workloads.

Run: ``python -m agentfabric.studio.worker --data-dir DIR``. Any number of
workers may run; the lease epoch fences stale ones. Errors are logged as a job
id and an error type only, never payloads.
"""

import argparse
import json
import os
import signal
import sqlite3
import sys
import random
import threading
import time
import uuid

import agentfabric as af
from agentfabric.errors import AgentFabricError, RuntimeBusy

from . import jobs, pgdb
from .config import Settings, load_settings, production_problems
from .db import connect, epoch_sql, open_db
from .journal_reader import JournalBusy
from .revisions import UnknownRevision
from .runner import run_evaluation_job, run_scenario_job
from .scenarios import ExecutionError
from .util import now_iso

RETRYABLE = (OSError, sqlite3.OperationalError, ExecutionError, JournalBusy, TimeoutError) + (
    (pgdb.psycopg.OperationalError,) if pgdb.psycopg is not None else ())
LOGIC_ERRORS = (AgentFabricError, ValueError, KeyError, UnknownRevision, AssertionError, TypeError)


def _log(event, **fields):
    print(json.dumps({"ts": now_iso(), "event": event, **fields}, sort_keys=True), file=sys.stderr, flush=True)


def heartbeat(conn, worker_id):
    conn.execute(f"INSERT INTO workers(id,pid,started_at,heartbeat_ts,runtime_version) VALUES (?,?,?,{epoch_sql(conn)},?) "
                 "ON CONFLICT(id) DO UPDATE SET heartbeat_ts=excluded.heartbeat_ts",
                 (worker_id, os.getpid(), now_iso(), af.__version__))


def new_worker_id():
    """Unique across hosts, containers (pid 1 everywhere) and restarts within the same second."""
    return f"worker-{os.getpid()}-{uuid.uuid4().hex[:12]}"


def idle_wait(settings, idle_rounds):
    """Adaptive idle backoff with jitter: poll quickly after work, back off to ``max_poll_interval`` when idle."""
    ceiling = max(settings.max_poll_interval, settings.poll_interval)
    return min(ceiling, settings.poll_interval * (2 ** min(idle_rounds, 10))) * random.uniform(0.75, 1.0)


def execute_job(conn, settings, job, worker_id):
    request = json.loads(job["request_json"])

    def renew():  # the LeaseKeeper thread renews continuously for every kind; this boundary hook is a cheap extra check
        jobs.check_cancel(conn, job["id"])

    if job["kind"] == "scenario_run":
        return run_scenario_job(conn, settings, job, request)
    if job["kind"] == "evaluation":
        return run_evaluation_job(conn, settings, job, request, renew)
    if job["kind"] == "reproduction":
        from .repro import run_reproduction_job
        return run_reproduction_job(conn, settings, job, request)
    raise ValueError("unknown job kind")


def run_worker(settings: Settings, *, worker_id=None, stop: threading.Event | None = None, max_jobs=None):
    worker_id = worker_id or new_worker_id()
    stop = stop or threading.Event()
    conn = open_db(settings)
    done, idle = 0, 0
    _log("worker_started", worker=worker_id)
    while not stop.is_set():
        heartbeat(conn, worker_id)
        job = jobs.claim(conn, worker_id, settings.lease_seconds)
        if job is None:
            stop.wait(idle_wait(settings, idle))
            idle += 1
            continue
        idle = 0
        try:
            with jobs.LeaseKeeper(lambda: connect(settings.control_db), job, worker_id, settings.lease_seconds,
                                  on_renew=lambda c: heartbeat(c, worker_id)):
                result = execute_job(conn, settings, job, worker_id)
                jobs.finish_ok(conn, job["id"], worker_id, job["lease_epoch"], result)
            _log("job_succeeded", job=job["id"])
        except jobs.StaleLease:
            _log("job_abandoned_stale_lease", job=job["id"])
        except jobs.DispatchRefused:
            _log("job_abandoned_dispatch_fenced", job=job["id"])
        except jobs.JobCancelled:
            try:
                jobs.finish_error(conn, job["id"], worker_id, job["lease_epoch"], "cancelled", retryable=False)
            except jobs.StaleLease:
                pass
            _log("job_cancelled", job=job["id"])
        except Exception as exc:  # classify; never log payloads
            retryable = isinstance(exc, RuntimeBusy) or (
                isinstance(exc, RETRYABLE) and not isinstance(exc, LOGIC_ERRORS))
            try:
                outcome = jobs.finish_error(conn, job["id"], worker_id, job["lease_epoch"],
                                            type(exc).__name__, retryable=retryable)
            except jobs.StaleLease:
                outcome = "stale"
            _log("job_error", job=job["id"], error=type(exc).__name__, outcome=outcome)
        done += 1
        if max_jobs is not None and done >= max_jobs:
            break
    conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir")
    parser.add_argument("--max-jobs", type=int)
    args = parser.parse_args(argv)
    settings = load_settings()
    if args.data_dir:
        settings = Settings(**{**settings.__dict__, "data_dir": __import__("pathlib").Path(args.data_dir).resolve(),
                               "data_dir_explicit": True})
    problems = production_problems(settings)
    if problems:
        print("Refusing to start in production: " + "; ".join(problems), file=sys.stderr)
        return 2
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    run_worker(settings, stop=stop, max_jobs=args.max_jobs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
