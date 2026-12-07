"""AgentFabric Studio control-plane HTTP API (``/v1``).

Authentication: ``Authorization: Bearer afk_...``. Every query is scoped to the
caller's workspace; a foreign id is indistinguishable from a missing one (404).
Errors always look like ``{"error": {"code", "message", "request_id"}}`` and never
echo request bodies.
"""

import json
import hashlib
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, FileResponse

import agentfabric as af
from agentfabric.errors import AgentFabricError
from agentfabric.storage import SCHEMA_VERSION

from . import API_VERSION, FIXTURE_VERSION, RUNTIME_IDENTITY
from . import connections as conns
from . import contract_service as cs
from . import actions as act
from . import contracts as ctr
from . import reconcile as rec
from . import release as rel
from .provider_adapters import STRIPE_BASE, TEST_KEY, StripeTestProvider, load_providers
from . import incidents as inc
from . import otlp
from . import connectors as cx
from . import intel_projection, intelligence
from . import verification as vf
from . import evidence_gaps as eg
from . import telemetry
from . import diagnostics
from ..connectors.kit import EgressPolicy
from . import repro
from .sandbox import get_sandbox
from . import evals, jobs, schemas, verify, views
from . import evidence as ev
from .auth import (INGEST_ROLES, READ_ROLES, WRITE_ROLES, AuthError, Principal, audit, authenticate, create_key,
                   revoke_key)
from .config import Settings, load_settings, production_problems
from .db import MIGRATIONS, connect, hold_lock, open_db, release_locks, schema_version, tx
from .ingest import MAX_BATCH, MAX_PAYLOAD_BYTES, IngestError, execution_view
from .ingest import chain_ok as ingest_chain_ok
from .ingest import ingest as ingest_events
from .artifacts import ArtifactCorrupt, ArtifactMissing
from . import dispatch as disp
from . import executions as ex
from .vault import SecretUnreadable, VaultError, open_vault
from .limits import DEFAULT_QUOTAS, DEFAULT_RATES, Limiter, SharedLimiter, QuotaExceeded, RateLimited, enforce_quota, parse_pairs
from .journal_reader import JournalBusy, JournalReader
from .revisions import REVISIONS, UnknownRevision, get_revision, list_revisions
from .scenarios import CATALOG, P, read_jsonl
from .util import new_id, now_iso

IDEMPOTENCY = re.compile(r"^[A-Za-z0-9_.:\-]{8,128}$")


class ApiError(Exception):
    def __init__(self, code, status, message=""):
        super().__init__(code)
        self.code, self.status, self.message = code, status, message or code.replace("_", " ")


def _err(request, status, code, message):
    rid = getattr(request.state, "request_id", "-")
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message, "request_id": rid}},
                        headers={"X-Request-Id": rid})


def create_app(settings: Optional[Settings] = None, providers=None) -> FastAPI:
    settings = settings or load_settings()
    problems = production_problems(settings)
    if problems:
        raise RuntimeError("Refusing to start in production: " + "; ".join(problems))
    boot = open_db(settings)  # runs migrations
    boot.close()
    app = FastAPI(title="AgentFabric Studio API", version=API_VERSION, docs_url=None, redoc_url=None,
                  openapi_url="/v1/openapi.json")
    app.state.settings = settings
    app.state.providers = providers if providers is not None else load_providers()

    # ------------------------------------------------------------ plumbing
    @app.middleware("http")
    async def guard(request: Request, call_next):
        rid = request.headers.get("x-request-id", "")
        request.state.request_id = rid if re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", rid) else uuid.uuid4().hex[:16]
        started = diagnostics.begin(request.state.request_id)
        status = 0
        try:
            if request.method in ("POST", "PUT", "PATCH"):
                length = request.headers.get("content-length")
                if length is None:
                    response = _err(request, 411, "length_required", "Content-Length is required")
                    status = response.status_code
                    return response
                is_upload = request.method == "PUT" and request.url.path.startswith("/v1/artifacts/intents/") and request.url.path.endswith("/content")
                if not length.isdigit() or int(length) > (settings.max_artifact_bytes if is_upload else settings.max_body_bytes):
                    response = _err(request, 413, "payload_too_large", "Request body is too large")
                    status = response.status_code
                    return response
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-Id"] = request.state.request_id
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        finally:
            diagnostics.end(started, status)

    @app.exception_handler(ApiError)
    async def _api_error(request, exc):
        return _err(request, exc.status, exc.code, exc.message)

    @app.exception_handler(AuthError)
    async def _auth_error(request, exc):
        return _err(request, exc.status, exc.code, "Authentication failed" if exc.status == 401 else "Not permitted")

    @app.exception_handler(IngestError)
    async def _ingest_error(request, exc):
        return _err(request, exc.status, exc.code, exc.code.replace("_", " "))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request, exc):
        fields = [".".join(str(p) for p in e["loc"] if p != "body") + ": " + e["type"] for e in exc.errors()][:8]
        return _err(request, 422, "invalid_request", "Invalid request: " + "; ".join(fields))

    @app.exception_handler(Exception)
    async def _unhandled(request, exc):
        return _err(request, 500, "internal_error", "Unexpected server error")

    def get_conn():
        conn = connect(settings.control_db, settings=settings)
        try:
            yield conn
        finally:
            try:
                release_locks(conn)  # quota locks live exactly as long as the request that took them
            finally:
                conn.close()

    try:
        vault = open_vault(settings)
    except VaultError as exc:
        raise RuntimeError(f"Refusing to start: {exc}") from None
    rates = parse_pairs(settings.rate_limits, DEFAULT_RATES, "rate limit")
    limiter = SharedLimiter(rates) if settings.rate_limit_mode == "shared" else Limiter(rates)
    quotas = parse_pairs(settings.quotas, DEFAULT_QUOTAS, "quota")

    def enforce(conn, principal, resource):
        hold_lock(conn, f"quota:{principal.workspace_id}:{resource}")  # check and insert are one atomic step per workspace+resource
        try:
            enforce_quota(conn, principal.workspace_id, resource, quotas)
        except QuotaExceeded as exc:
            with tx(conn):
                audit(conn, principal, "quota.exceeded", resource, "denied")
            raise exc

    @app.exception_handler(RateLimited)
    async def _rate_limited(request, exc):
        response = _err(request, 429, "rate_limited", "Too many requests; retry after the indicated delay")
        response.headers["Retry-After"] = str(exc.retry_after)
        return response

    @app.exception_handler(QuotaExceeded)
    async def _quota(request, exc):
        return _err(request, 429, "quota_exceeded", f"This workspace has reached its {exc.resource} limit")

    def require(*roles, kind=None):
        def dep(request: Request, conn=Depends(get_conn)) -> Principal:
            client = request.client.host if request.client else "unknown"
            if limiter.blocked(conn, client, "auth_fail"):  # throttled BEFORE the key is evaluated
                raise RateLimited(60.0 / limiter.rates["auth_fail"])
            try:
                principal = authenticate(conn, request.headers.get("authorization"))
            except AuthError as exc:
                if exc.status == 401:
                    try:
                        limiter.take(conn, client, "auth_fail")
                    except RateLimited:
                        pass
                raise
            limiter.take(conn, principal.workspace_id, "workspace")
            limiter.take(conn, principal.key_id, kind or ("read" if request.method in ("GET", "HEAD") else "write"))
            if principal.role not in roles:
                audit(conn, principal, "auth.forbidden", request.url.path, "denied")
                raise AuthError("forbidden", 403)
            return principal
        return dep

    reader = require(*READ_ROLES)
    operator = require(*WRITE_ROLES)
    ingester = require(*INGEST_ROLES, kind="ingest")

    def idem(key: Optional[str] = Header(default=None, alias="Idempotency-Key")):
        if not key or not IDEMPOTENCY.fullmatch(key):
            raise ApiError("idempotency_key_required", 400, "Provide an Idempotency-Key header (8-128 chars)")
        return key

    def submit_job(conn, principal, kind, request, key, attempts=3):
        if conn.execute("SELECT 1 FROM jobs WHERE workspace_id=? AND idempotency_key=?", (principal.workspace_id, key)).fetchone() is None:
            enforce(conn, principal, "bundle_bytes")  # new work only: replays of an existing job are always answered
        return jobs.submit(conn, principal.workspace_id, kind, request, key, attempts, max_active=settings.max_active_jobs)

    @app.exception_handler(ArtifactMissing)
    async def _artifact_missing(request, exc):
        return _err(request, 503, "artifact_missing", "The sealed run files are not available in the artifact store")

    @app.exception_handler(ArtifactCorrupt)
    async def _artifact_corrupt(request, exc):
        return _err(request, 422, "artifact_corrupt", "The sealed run files failed integrity verification")

    @app.exception_handler(jobs.QueueFull)
    async def _queue_full(request, exc):
        return _err(request, 429, "queue_full", "Too many queued or running jobs; wait for some to finish or cancel them")

    def run_or_404(conn, principal, run_id):
        row = conn.execute("SELECT * FROM runs WHERE id=? AND workspace_id=?", (run_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Run not found")
        return row

    def check_revision(name):
        try:
            return get_revision(name)
        except UnknownRevision:
            raise ApiError("unknown_revision", 422, f"Revision is not registered: {name}") from None

    # ------------------------------------------------------------ meta
    @app.get("/v1/health", response_model=schemas.Health, tags=["meta"])
    def health():
        """Liveness only: the process is up. Use /v1/ready to know whether it can do work."""
        return {"status": "ok", "api_version": API_VERSION, "build": settings.build,
                "environment": settings.environment}

    @app.get("/v1/ready", response_model=schemas.Ready, tags=["meta"],
             responses={503: {"model": schemas.Ready}})
    def ready():
        """Readiness: database migrated, storage writable, and whether a worker is alive."""
        checks, hard_failure = [], False
        try:
            conn = connect(settings.control_db)
            try:
                version = schema_version(conn)
                current = version == len(MIGRATIONS)
                checks.append({"id": "database", "state": "pass" if current else "fail",
                               "detail": f"schema v{version}" if current else f"schema v{version}, expected v{len(MIGRATIONS)}"})
                hard_failure = hard_failure or not current
                workers = conns.worker_status(conn, settings)
            finally:
                conn.close()
        except Exception:  # never echo driver errors to an unauthenticated caller
            checks.append({"id": "database", "state": "fail", "detail": "control-plane database unreachable"})
            hard_failure, workers = True, {"alive": False, "count": 0}
        try:
            probe = settings.data_dir / f".ready-{os.getpid()}"
            probe.write_text("x")
            probe.unlink()
            checks.append({"id": "storage", "state": "pass", "detail": "data directory writable"})
        except OSError:
            checks.append({"id": "storage", "state": "fail", "detail": "data directory not writable"})
            hard_failure = True
        checks.append({"id": "worker", "state": "pass" if workers["alive"] else "warn",
                       "detail": f"{workers['count']} worker(s) alive" if workers["alive"]
                       else "no worker heartbeat: jobs will queue"})
        status = "unavailable" if hard_failure else ("ready" if workers["alive"] else "degraded")
        return JSONResponse(status_code=503 if hard_failure else 200,
                            content={"status": status, "checks": checks})

    @app.get("/v1/runtime/capabilities", response_model=schemas.Capabilities, tags=["meta"])
    def capabilities(principal=Depends(reader), conn=Depends(get_conn)):
        return {
            "api_version": API_VERSION, "fixture_version": FIXTURE_VERSION,
            "runtime": {"identity": RUNTIME_IDENTITY, "journal_schema_version": SCHEMA_VERSION,
                        "definition_schemas": [1, 2], "storage": "sqlite"},
            "scenarios": list(CATALOG), "revisions": list_revisions(),
            "worker": conns.worker_status(conn, settings),
            "runner": {"mode": get_sandbox(settings, principal.workspace_id).mode, "available": get_sandbox(settings, principal.workspace_id).available()[0],
                       "reason": None if get_sandbox(settings, principal.workspace_id).available()[0] else get_sandbox(settings, principal.workspace_id).available()[1]},
            "features": {"native_scenarios": True, "paired_evaluations": True, "regression_suites": True,
                         "external_ingestion": True, "otlp_traces": True, "incidents": True,
                         "isolated_reproduction": get_sandbox(settings, principal.workspace_id).available()[0], "replay_verification": True, "evidence_export": True,
                         "job_cancellation": True, "manual_reconciliation": True, "approvals": True,
                         "postgres_execution": False, "server_sent_events": False},
            "unsupported_reasons": {
                "approvals": "Deployment approval needs human sign-off on non-synthetic evidence; this build only reports eligibility for review. Agent action approvals are separate (/v1/action-requests).",
                "enforcement": "Action approvals bind only calls routed through the control boundary; passive observation cannot prevent an external action.",
                "postgres_execution": "The control plane can run on PostgreSQL (AGENTFABRIC_DATABASE_URL). Running governed executions against PostgreSQL ledgers from Studio jobs is not enabled.",
                "server_sent_events": "State is polled; SSE is deferred until polling is a measured bottleneck.",
                "external_replay": "Externally observed executions are recorded, not replayable or controllable.",
            },
            "limits": {"max_body_bytes": settings.max_body_bytes, "max_ingest_batch": MAX_BATCH,
                       "max_ingest_payload_bytes": MAX_PAYLOAD_BYTES},
        }

    @app.get("/v1/scenarios", response_model=schemas.ScenarioList, tags=["meta"])
    def scenarios(principal=Depends(reader)):
        return {"items": list(CATALOG.values())}

    @app.get("/v1/revisions", response_model=schemas.RevisionList, tags=["meta"])
    def revisions(principal=Depends(reader)):
        return {"items": list_revisions()}

    # ------------------------------------------------------------ connections
    @app.get("/v1/connections", response_model=schemas.ConnectionList, tags=["connections"])
    def list_connections(principal=Depends(reader), conn=Depends(get_conn)):
        rows = conn.execute("SELECT * FROM connections WHERE workspace_id=? ORDER BY created_at",
                            (principal.workspace_id,)).fetchall()
        return {"items": [conns.view(r, conn) for r in rows]}

    @app.post("/v1/connections", status_code=201, response_model=schemas.ConnectionCreated, tags=["connections"])
    def create_connection(body: schemas.ConnectionCreate, principal=Depends(operator), conn=Depends(get_conn)):
        enforce(conn, principal, "connections")
        if conn.execute("SELECT 1 FROM connections WHERE workspace_id=? AND name=?",
                        (principal.workspace_id, body.name)).fetchone():
            raise ApiError("connection_exists", 409, "A connection with this name already exists")
        cid = new_id("conn")
        ingest_key_id, token = None, None
        if body.kind == "python_sdk":
            ingest_key_id, token = create_key(conn, principal.workspace_id, "ingest", f"ingest:{body.name}", connection_id=cid)
        caps = conns.NATIVE_CAPABILITIES if body.kind == "native_runtime" else conns.SDK_CAPABILITIES
        status = "unverified" if body.kind == "native_runtime" else "awaiting_events"
        with tx(conn):
            conn.execute("INSERT INTO connections(id,workspace_id,kind,name,status,capabilities_json,ingest_key_id,"
                         "created_at) VALUES (?,?,?,?,?,?,?,?)",
                         (cid, principal.workspace_id, body.kind, body.name, status, json.dumps(caps),
                          ingest_key_id, now_iso()))
            audit(conn, principal, "connection.create", cid, detail={"kind": body.kind})
        out = conns.view(conn.execute("SELECT * FROM connections WHERE id=?", (cid,)).fetchone(), conn)
        out["ingest_token"] = token  # shown exactly once
        return out

    @app.post("/v1/connections/{connection_id}/verify", response_model=schemas.ConnectionView, tags=["connections"])
    def verify_connection(connection_id: str, principal=Depends(operator), conn=Depends(get_conn)):
        row = conn.execute("SELECT * FROM connections WHERE id=? AND workspace_id=?",
                           (connection_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Connection not found")
        if row["kind"] == "native_runtime":
            status, verification = conns.verify_native(conn, settings)
        else:
            count = conn.execute(
                "SELECT COUNT(*) FROM external_events ee JOIN external_executions x ON x.id=ee.execution_id "
                "WHERE x.connection_id=?", (row["id"],)).fetchone()[0]
            key = conn.execute("SELECT revoked_at FROM api_keys WHERE id=?", (row["ingest_key_id"],)).fetchone()
            active = bool(key and key["revoked_at"] is None)
            status = "receiving" if (count and active) else ("awaiting_events" if active else "failed")
            verification = {"checks": [
                {"id": "ingest_key", "state": "pass" if active else "fail", "detail": "ingest key active" if active else "ingest key revoked"},
                {"id": "events_received", "state": "pass" if count else "fail",
                 "detail": f"{count} event(s) received" if count else "no events received yet"}],
                "verified_at": now_iso()}
        conns.apply_verification(conn, row["id"], status, verification)
        with tx(conn):
            audit(conn, principal, "connection.verify", row["id"], detail={"status": status})
        return conns.view(conn.execute("SELECT * FROM connections WHERE id=?", (row["id"],)).fetchone(), conn)

    def sdk_connection(conn, principal, connection_id):
        row = conn.execute("SELECT * FROM connections WHERE id=? AND workspace_id=?",
                           (connection_id, principal.workspace_id)).fetchone()
        if row is None or row["kind"] != "python_sdk":
            raise ApiError("not_found", 404, "Connection has no ingest key")
        return row

    @app.post("/v1/connections/{connection_id}/rotate-key", status_code=201, response_model=schemas.ConnectionCreated, tags=["connections"])
    def rotate_ingest_key(connection_id: str, body: schemas.ConnectionRotate, principal=Depends(operator), conn=Depends(get_conn)):
        """Issue a new ingest key. The previous key stops working now, or after ``grace_seconds`` so a deployed agent
        can be updated without dropping events. The new token is shown exactly once."""
        row = sdk_connection(conn, principal, connection_id)
        previous = row["ingest_key_id"]
        new_id_, token = create_key(conn, principal.workspace_id, "ingest", f"ingest:{row['name']}", connection_id=row["id"])
        with tx(conn):
            conn.execute("UPDATE connections SET ingest_key_id=? WHERE id=?", (new_id_, row["id"]))
            # Retire every older live key now, except the immediate predecessor when a grace window was requested.
            conn.execute("UPDATE api_keys SET revoked_at=? WHERE connection_id=? AND id NOT IN (?,?) AND revoked_at IS NULL",
                         (now_iso(), row["id"], new_id_, previous or ""))
            if previous:
                if body.grace_seconds:
                    conn.execute("UPDATE api_keys SET expires_at=? WHERE id=? AND revoked_at IS NULL",
                                 (datetime.fromtimestamp(time.time() + body.grace_seconds, timezone.utc)
                                  .isoformat(timespec="milliseconds").replace("+00:00", "Z"), previous))
                else:
                    conn.execute("UPDATE api_keys SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (now_iso(), previous))
            audit(conn, principal, "ingest_key.rotate", row["id"], detail={"grace_seconds": body.grace_seconds})
        out = conns.view(conn.execute("SELECT * FROM connections WHERE id=?", (row["id"],)).fetchone(), conn)
        out["ingest_token"] = token
        return out

    @app.delete("/v1/connections/{connection_id}/ingest-key", status_code=204, tags=["connections"])
    def revoke_ingest_key(connection_id: str, principal=Depends(operator), conn=Depends(get_conn)):
        """Revoke every ingest key of the connection immediately, including one inside a rotation grace window."""
        row = sdk_connection(conn, principal, connection_id)
        with tx(conn):
            conn.execute("UPDATE api_keys SET revoked_at=? WHERE (connection_id=? OR id=?) AND revoked_at IS NULL",
                         (now_iso(), row["id"], row["ingest_key_id"]))
            audit(conn, principal, "ingest_key.revoke", row["id"])
        return Response(status_code=204)

    # ------------------------------------------------------------ jobs
    def _accepted(job, created):
        view = jobs.public(job)
        view["replayed"] = not created
        return JSONResponse(status_code=202 if created else 200, content=view)

    @app.post("/v1/jobs/{job_id}/cancel", response_model=schemas.JobView, tags=["jobs"])
    def cancel_job(job_id: str, principal=Depends(operator), conn=Depends(get_conn)):
        """Cancel a job. A queued job never starts. A running job stops at its next safe boundary (before the next
        run of an evaluation); a single scenario run that has already started cannot be interrupted, and effects
        already dispatched are never rolled back."""
        try:
            outcome, row = jobs.cancel(conn, principal.workspace_id, job_id)
        except LookupError:
            raise ApiError("not_found", 404, "Job not found") from None
        except jobs.NotCancellable as exc:
            raise ApiError("job_not_cancellable", 409, f"The job already finished ({exc})") from None
        with tx(conn):
            audit(conn, principal, "job.cancel", job_id, detail={"outcome": outcome})
        return jobs.public(row)

    @app.post("/v1/jobs/scenario-runs", response_model=schemas.JobAccepted, status_code=202, tags=["jobs"])
    def submit_scenario_run(body: schemas.ScenarioRunRequest, principal=Depends(operator), key=Depends(idem),
                            conn=Depends(get_conn)):
        check_revision(body.revision)
        if body.reproduces_run_id:
            original = run_or_404(conn, principal, body.reproduces_run_id)
            if original["scenario_id"] != body.scenario_id:
                raise ApiError("scenario_mismatch", 422, "The run to reproduce belongs to another scenario")
        try:
            job, created = submit_job(conn, principal, "scenario_run", body.model_dump(), key,
                                       settings.max_attempts)
        except jobs.IdempotencyConflict:
            raise ApiError("idempotency_conflict", 409, "Idempotency-Key was already used for a different request") from None
        if created:
            with tx(conn):
                audit(conn, principal, "job.scenario_run", job["id"], detail={"scenario": body.scenario_id, "revision": body.revision})
        return _accepted(job, created)

    @app.post("/v1/jobs/evaluations", response_model=schemas.JobAccepted, status_code=202, tags=["jobs"])
    def submit_evaluation(body: schemas.EvaluationRequest, principal=Depends(operator), key=Depends(idem),
                          conn=Depends(get_conn)):
        check_revision(body.baseline_revision)
        check_revision(body.candidate_revision)
        suite, _ = evals.current_suite(conn, principal.workspace_id)
        if not suite:
            raise ApiError("empty_suite", 409, "Add at least one regression case before evaluating a release")
        request = {**body.model_dump(), "scenario_ids": suite}
        try:
            job, created = submit_job(conn, principal, "evaluation", request, key, settings.max_attempts)
        except jobs.IdempotencyConflict:
            raise ApiError("idempotency_conflict", 409, "Idempotency-Key was already used for a different request") from None
        if created:
            with tx(conn):
                audit(conn, principal, "job.evaluation", job["id"], detail={"candidate": body.candidate_revision})
        return _accepted(job, created)

    @app.get("/v1/jobs/{job_id}", response_model=schemas.JobView, tags=["jobs"])
    def get_job(job_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = jobs.get(conn, principal.workspace_id, job_id)
        if row is None:
            raise ApiError("not_found", 404, "Job not found")
        return jobs.public(row)

    @app.get("/v1/jobs", response_model=schemas.JobList, tags=["jobs"])
    def list_jobs(status: Optional[schemas.JobStatus] = None, limit: int = Query(30, ge=1, le=100),
                  principal=Depends(reader), conn=Depends(get_conn)):
        sql, args = "SELECT * FROM jobs WHERE workspace_id=?", [principal.workspace_id]
        if status:
            sql, args = sql + " AND status=?", args + [status]
        rows = conn.execute(sql + " ORDER BY created_at DESC, id DESC LIMIT ?", args + [limit]).fetchall()
        return {"items": [jobs.public(r) for r in rows]}

    # ------------------------------------------------------------ runs
    @app.get("/v1/runs", response_model=schemas.RunList, tags=["runs"])
    def list_runs(scenario_id: Optional[schemas.ScenarioId] = None, role: Optional[schemas.Role] = None,
                  provenance: Optional[str] = None, limit: int = Query(50, ge=1, le=200), before: Optional[str] = None,
                  principal=Depends(reader), conn=Depends(get_conn)):
        sql, args = "SELECT * FROM runs WHERE workspace_id=?", [principal.workspace_id]
        for col, val in (("scenario_id", scenario_id), ("role", role), ("provenance", provenance)):
            if val:
                sql, args = sql + f" AND {col}=?", args + [val]
        if before:
            sql, args = sql + " AND created_at < ?", args + [before]
        rows = conn.execute(sql + " ORDER BY created_at DESC, id DESC LIMIT ?", args + [limit]).fetchall()
        return {"items": [views.run_summary(r) for r in rows],
                "next_cursor": rows[-1]["created_at"] if len(rows) == limit else None}

    @app.get("/v1/runs/{run_id}", response_model=schemas.RunDetail, tags=["runs"])
    def get_run(run_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        return views.run_detail(conn, run_or_404(conn, principal, run_id))

    @app.get("/v1/runs/{run_id}/events", response_model=schemas.RunEvents, tags=["runs"])
    def run_events(run_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = run_or_404(conn, principal, run_id)
        spec = ev.spec_from_row(conn, row)
        if not spec.governed:
            return {"authoritative": False, "source": "agent_log", "events": read_jsonl(P(spec.run_dir).agent)}
        try:
            with JournalReader(P(spec.run_dir).journal) as r:
                return {"authoritative": True, "source": "journal", "events": r.events(spec.namespace, spec.run_id)}
        except JournalBusy:
            raise ApiError("journal_busy", 409, "The journal is being written; retry shortly") from None
        except FileNotFoundError:
            raise ApiError("journal_not_started", 409, "The run has not written a journal yet") from None
        except AgentFabricError:
            raise ApiError("journal_invalid", 422, "The journal failed integrity verification") from None

    @app.get("/v1/runs/{run_id}/steps", response_model=schemas.RunSteps, tags=["runs"])
    def run_steps(run_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = run_or_404(conn, principal, run_id)
        spec = ev.spec_from_row(conn, row)
        if not spec.governed:
            steps = {}
            for e in read_jsonl(P(spec.run_dir).agent):
                if "step" in e:
                    s = steps.setdefault(e["step"], {"id": e["step"], "attempts": 0, "status": "pending"})
                    if e["event"] == "step_started":
                        s["attempts"] += 1
                        s["status"] = "running"
                    elif e["event"] == "step_succeeded":
                        s["status"] = "succeeded"
                    elif e["event"] == "step_failed":
                        s["status"] = "failed"
            return {"authoritative": False, "source": "agent_log", "steps": list(steps.values())}
        try:
            with JournalReader(P(spec.run_dir).journal) as r:
                state = r.replay(spec.namespace, spec.run_id)
        except JournalBusy:
            raise ApiError("journal_busy", 409, "The journal is being written; retry shortly") from None
        except FileNotFoundError:
            raise ApiError("journal_not_started", 409, "The run has not written a journal yet") from None
        except AgentFabricError:
            raise ApiError("journal_invalid", 422, "The journal failed integrity verification") from None
        defs = {s["id"]: s for s in state["definition"]["steps"]}
        return {"authoritative": True, "source": "journal", "status": state["status"], "steps": [
            {"id": sid, "tool": defs[sid]["tool"], "kind": defs[sid]["kind"], "status": rec["status"],
             "attempt": rec["attempt"], "effect_key": rec["effect_key"], "result": rec["result"], "error": rec["error"]}
            for sid, rec in state["steps"].items()]}

    @app.get("/v1/runs/{run_id}/evidence", response_model=schemas.EvidenceExport, tags=["runs"])
    def run_evidence(run_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = run_or_404(conn, principal, run_id)
        if row["completed_at"] is None:
            raise ApiError("run_in_progress", 409, "Evidence exists only after the run completes")
        ok, problems = ev.check_integrity(conn, row)
        if not ok:
            raise ApiError("evidence_corrupt", 422, "Evidence failed integrity verification: " + ", ".join(problems))
        payload, digest = ev.load(conn, run_id)
        return {"digest": digest, "payload": payload}

    @app.post("/v1/runs/{run_id}/replay-verify", response_model=schemas.ReplayVerification, tags=["runs"])
    def replay_verify(run_id: str, principal=Depends(operator), conn=Depends(get_conn)):
        row = run_or_404(conn, principal, run_id)
        if row["completed_at"] is None or row["execution_status"] == "abandoned":
            raise ApiError("run_not_replayable", 409, "Only completed runs can be replay-verified")
        result = verify.replay_verify(ev.spec_from_row(conn, row))
        with tx(conn):
            audit(conn, principal, "run.replay_verify", run_id, detail={"verified": bool(result.get("verified"))})
        return result

    # ------------------------------------------------------------ failures & cases
    @app.get("/v1/failures", response_model=schemas.FailureList, tags=["failures"])
    def list_failures(candidate_revision: Optional[str] = Query(None, max_length=128), principal=Depends(reader),
                      conn=Depends(get_conn)):
        return {"items": views.failures(conn, principal.workspace_id, candidate_revision)}

    @app.post("/v1/failures/{scenario_id}/reproduce", response_model=schemas.JobAccepted, status_code=202,
              tags=["failures"])
    def reproduce(scenario_id: schemas.ScenarioId, principal=Depends(operator), key=Depends(idem),
                  conn=Depends(get_conn)):
        run = conn.execute(
            "SELECT * FROM runs WHERE workspace_id=? AND scenario_id=? AND role='baseline' AND completed_at IS NOT NULL "
            "AND execution_status!='abandoned' AND regression_passed=0 ORDER BY completed_at DESC LIMIT 1",
            (principal.workspace_id, scenario_id)).fetchone()
        if run is None:
            raise ApiError("no_failure_to_reproduce", 409, "No detected failure exists for this scenario yet")
        request = {"scenario_id": scenario_id, "revision": run["revision"], "role": "baseline",
                   "reproduces_run_id": run["id"]}
        try:
            job, created = submit_job(conn, principal, "scenario_run", request, key, settings.max_attempts)
        except jobs.IdempotencyConflict:
            raise ApiError("idempotency_conflict", 409, "Idempotency-Key was already used for a different request") from None
        if created:
            with tx(conn):
                audit(conn, principal, "failure.reproduce", job["id"], detail={"scenario": scenario_id})
        return _accepted(job, created)

    def case_view(r):
        return {"id": r["id"], "scenario_id": r["scenario_id"], "title": r["title"], "note": r["note"],
                "source_run_id": r["source_run_id"], "in_suite": bool(r["in_suite"]), "created_at": r["created_at"]}

    @app.get("/v1/regression-cases", response_model=schemas.RegressionCaseList, tags=["regression"])
    def list_cases(principal=Depends(reader), conn=Depends(get_conn)):
        rows = conn.execute("SELECT * FROM regression_cases WHERE workspace_id=? ORDER BY scenario_id",
                            (principal.workspace_id,)).fetchall()
        suite, digest = evals.current_suite(conn, principal.workspace_id)
        return {"items": [case_view(r) for r in rows], "suite": suite, "suite_digest": digest}

    @app.post("/v1/regression-cases", status_code=201, response_model=schemas.RegressionCase, tags=["regression"])
    def add_case(body: schemas.RegressionCaseCreate, principal=Depends(operator), conn=Depends(get_conn)):
        enforce(conn, principal, "regression_cases")
        if body.source_run_id:
            run = run_or_404(conn, principal, body.source_run_id)
            if run["scenario_id"] != body.scenario_id or run["completed_at"] is None:
                raise ApiError("invalid_source_run", 422, "Source run must be a completed run of the same scenario")
        with tx(conn):
            existing = conn.execute("SELECT id FROM regression_cases WHERE workspace_id=? AND scenario_id=?",
                                    (principal.workspace_id, body.scenario_id)).fetchone()
            if existing:
                conn.execute("UPDATE regression_cases SET in_suite=1, note=COALESCE(?,note), "
                             "source_run_id=COALESCE(?,source_run_id) WHERE id=?",
                             (body.note, body.source_run_id, existing["id"]))
                case_id = existing["id"]
            else:
                case_id = new_id("case")
                conn.execute("INSERT INTO regression_cases(id,workspace_id,scenario_id,title,note,source_run_id,in_suite,"
                             "created_at) VALUES (?,?,?,?,?,?,1,?)",
                             (case_id, principal.workspace_id, body.scenario_id, CATALOG[body.scenario_id]["title"],
                              body.note, body.source_run_id, now_iso()))
            audit(conn, principal, "regression_case.add", case_id, detail={"scenario": body.scenario_id})
        return case_view(conn.execute("SELECT * FROM regression_cases WHERE id=?", (case_id,)).fetchone())

    @app.patch("/v1/regression-cases/{case_id}", response_model=schemas.RegressionCase, tags=["regression"])
    def patch_case(case_id: str, body: schemas.RegressionCasePatch, principal=Depends(operator), conn=Depends(get_conn)):
        row = conn.execute("SELECT * FROM regression_cases WHERE id=? AND workspace_id=?",
                           (case_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Regression case not found")
        with tx(conn):
            conn.execute("UPDATE regression_cases SET in_suite=? WHERE id=?", (int(body.in_suite), case_id))
            audit(conn, principal, "regression_case.suite", case_id, detail={"in_suite": body.in_suite})
        return case_view(conn.execute("SELECT * FROM regression_cases WHERE id=?", (case_id,)).fetchone())

    @app.delete("/v1/regression-cases/{case_id}", status_code=204, tags=["regression"])
    def delete_case(case_id: str, principal=Depends(operator), conn=Depends(get_conn)):
        with tx(conn):
            n = conn.execute("DELETE FROM regression_cases WHERE id=? AND workspace_id=?",
                             (case_id, principal.workspace_id)).rowcount
            if n:
                audit(conn, principal, "regression_case.delete", case_id)
        if not n:
            raise ApiError("not_found", 404, "Regression case not found")

    # ------------------------------------------------------------ evaluations & releases
    @app.get("/v1/evaluations", response_model=schemas.EvaluationList, tags=["releases"])
    def list_evaluations(principal=Depends(reader), conn=Depends(get_conn)):
        rows = conn.execute("SELECT * FROM evaluations WHERE workspace_id=? ORDER BY created_at DESC LIMIT 30",
                            (principal.workspace_id,)).fetchall()
        return {"items": [evals.evaluation_view(conn, r) for r in rows]}

    def evaluation_or_404(conn, principal, evaluation_id):
        row = conn.execute("SELECT * FROM evaluations WHERE id=? AND workspace_id=?",
                           (evaluation_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Evaluation not found")
        return row

    @app.get("/v1/evaluations/{evaluation_id}", response_model=schemas.EvaluationView, tags=["releases"])
    def get_evaluation(evaluation_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        return evals.evaluation_view(conn, evaluation_or_404(conn, principal, evaluation_id))

    @app.get("/v1/evaluations/{evaluation_id}/report", response_model=schemas.EvaluationReport,
             response_model_by_alias=True, tags=["releases"])
    def evaluation_report(evaluation_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = evaluation_or_404(conn, principal, evaluation_id)
        if row["status"] != "complete":
            raise ApiError("evaluation_in_progress", 409, "The evaluation has not completed")
        runs, problems = [], []
        for pair in evals.pair_rows(conn, row["id"]):
            for run_id in (pair["baseline_run_id"], pair["candidate_run_id"]):
                run = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
                ok, why = ev.check_integrity(conn, run)
                if not ok:
                    problems.append(f"{run_id}: {', '.join(why)}")
                    continue
                payload, digest = ev.load(conn, run_id)
                runs.append({"summary": views.run_summary(run), "evidence_digest": digest, "evidence": payload})
        if problems:
            raise ApiError("evidence_corrupt", 422, "Evidence failed integrity verification: " + "; ".join(problems))
        verdict = evals.release_verdict(conn, principal.workspace_id, row["baseline_revision"], row["candidate_revision"])
        return {"schema": "agentfabric.report/1", "exported_at": now_iso(), "evaluation": evals.evaluation_view(conn, row),
                "verdict_now": verdict, "runs": runs}

    @app.get("/v1/releases/verdict", response_model=schemas.ReleaseVerdict, tags=["releases"])
    def release_verdict(baseline: str = Query(..., max_length=128), candidate: str = Query(..., max_length=128),
                        principal=Depends(reader), conn=Depends(get_conn)):
        check_revision(baseline)
        check_revision(candidate)
        return evals.release_verdict(conn, principal.workspace_id, baseline, candidate)

    # ------------------------------------------------------------ external executions
    @app.post("/v1/ingest/events", response_model=schemas.IngestResult, tags=["ingest"])
    def ingest(body: schemas.IngestBatch, principal=Depends(ingester), conn=Depends(get_conn)):
        return ingest_events(conn, principal, [e.model_dump() for e in body.events])

    @app.post("/v1/otlp/v1/traces", response_class=Response, tags=["ingest"],
              responses={200: {"description": "Native span observations committed; counts in response headers"}})
    async def otlp_traces(request: Request, principal=Depends(ingester), conn=Depends(get_conn)):
        """Store native OTLP observations without asserting execution or business authority."""
        route_started = time.monotonic_ns()
        body = await request.body()
        content_type = request.headers.get("content-type", "")
        try:
            decode_started = time.monotonic_ns()
            spans = otlp.decode(body, content_type, request.headers.get("content-encoding"))
            diagnostics.record("otlp_decode", decode_started)
        except otlp.OtlpError as exc:
            payload, media = otlp.status_response(content_type, exc.code)
            return Response(content=payload, media_type=media, status_code=exc.status)
        try:
            ingest_started = time.monotonic_ns()
            counts = await run_in_threadpool(telemetry.ingest, conn, principal, spans,
                                             store_content=settings.store_content, raw_sha256=hashlib.sha256(body).hexdigest())
            diagnostics.record("telemetry_ingest", ingest_started)
        except IngestError as exc:
            payload, media = otlp.status_response(content_type, exc.code)
            return Response(content=payload, media_type=media, status_code=exc.status,
                            headers={"X-AgentFabric-Accepted-Spans": "0", "X-AgentFabric-Duplicate-Spans": "0",
                                     "X-AgentFabric-Rejected-Spans": str(len(spans))})
        message = (f"{counts['invalid']} invalid span(s), {counts['conflicts']} conflicting with stored evidence"
                   if counts["conflicts"] else "invalid span observation")
        payload, media = otlp.export_response(content_type, counts["rejected"], message)
        diagnostics.record("otlp_route", route_started)
        return Response(content=payload, media_type=media, headers={
            "X-AgentFabric-Conflicting-Spans": str(counts["conflicts"]),
            "X-AgentFabric-Accepted-Spans": str(counts["accepted"]),
            "X-AgentFabric-Duplicate-Spans": str(counts["duplicates"]),
            "X-AgentFabric-Rejected-Spans": str(counts["rejected"]), "X-AgentFabric-Observation-Schema": "1"})

    @app.post("/v1/otlp/legacy/v1/traces", response_class=Response, tags=["ingest"], deprecated=True)
    async def legacy_otlp_traces(request: Request, principal=Depends(ingester), conn=Depends(get_conn)):
        """Explicit compatibility route for pre-v2 single-agent projections; not native trace assurance."""
        body = await request.body()
        content_type = request.headers.get("content-type", "")
        try:
            spans = otlp.decode(body, content_type, request.headers.get("content-encoding"))
        except otlp.OtlpError as exc:
            raise ApiError(exc.code, exc.status) from None
        events = otlp.to_events(spans, store_content=settings.store_content)

        def store():
            for start in range(0, len(events), MAX_BATCH):
                ingest_events(conn, principal, events[start:start + MAX_BATCH])

        await run_in_threadpool(store)
        payload, media = otlp.empty_response(content_type)
        return Response(content=payload, media_type=media)

    @app.get("/v1/telemetry/traces/{trace_id}", response_model=schemas.TelemetryTrace, tags=["telemetry"])
    def get_telemetry_trace(trace_id: str, after: int = Query(0, ge=0), watermark: int | None = Query(None, ge=0), limit: int = Query(1000, ge=1, le=1000),
                            principal=Depends(reader), conn=Depends(get_conn)):
        result = telemetry.view(conn, principal.workspace_id, trace_id.lower(), after=after, watermark=watermark, limit=limit)
        if result is None:
            raise ApiError("not_found", 404, "Trace not found")
        return result

    @app.get("/v1/telemetry/incidents", response_model=schemas.TelemetryIncidentList, tags=["telemetry"])
    def list_telemetry_incidents(status: Optional[str] = Query(None, pattern="^(open|resolved|ignored)$"),
                                 service: Optional[str] = Query(None, max_length=128), limit: int = Query(100, ge=1, le=200),
                                 principal=Depends(reader), conn=Depends(get_conn)):
        """Failures observed in native traces, grouped by service, span and error. Observations, not verified business failures."""
        return {"incidents": telemetry.list_incidents(conn, principal.workspace_id, status=status, service=service, limit=limit)}

    @app.get("/v1/telemetry/incidents/{incident_id}", response_model=schemas.TelemetryIncidentDetail, tags=["telemetry"])
    def get_telemetry_incident(incident_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        result = telemetry.incident_detail(conn, principal.workspace_id, incident_id)
        if result is None:
            raise ApiError("not_found", 404, "Incident not found")
        return result

    @app.get("/v1/telemetry/traces/{trace_id}/verify", response_model=schemas.TelemetryVerify, tags=["telemetry"])
    def verify_telemetry_trace(trace_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        result = telemetry.verify_trace(conn, principal.workspace_id, trace_id.lower())
        if result is None:
            raise ApiError("not_found", 404, "Trace not found")
        return result

    @app.get("/v1/external-executions", response_model=schemas.ExternalExecutionList, tags=["external"])
    def list_external(principal=Depends(reader), conn=Depends(get_conn)):
        rows = conn.execute("SELECT * FROM external_executions WHERE workspace_id=? ORDER BY updated_at DESC LIMIT 100",
                            (principal.workspace_id,)).fetchall()
        return {"items": [execution_view(conn, r) for r in rows]}

    @app.get("/v1/external-executions/{execution_id}", response_model=schemas.ExternalExecution, tags=["external"])
    def get_external(execution_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = conn.execute("SELECT * FROM external_executions WHERE id=? AND workspace_id=?",
                           (execution_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Execution not found")
        return execution_view(conn, row, with_events=True)

    # ------------------------------------------------------------ incidents & reproduction
    def incident_or_404(conn, principal, incident_id):
        inc.sync(conn, principal.workspace_id)
        row = conn.execute("SELECT * FROM incidents WHERE id=? AND workspace_id=?", (incident_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Incident not found")
        return row

    def incident_summary(row):
        return {k: row[k] for k in ("id", "title", "classification", "severity", "status", "owner", "agent", "tool",
                                    "error_type", "occurrence_count", "first_seen", "last_seen", "fingerprint",
                                    "representative_execution_id")}

    def repro_error(exc):
        return ApiError(exc.code, exc.status, exc.message)

    @app.get("/v1/incidents", response_model=schemas.IncidentList, tags=["incidents"])
    def list_incidents(status: Optional[schemas.IncidentStatus] = None, classification: Optional[schemas.IncidentClass] = None,
                       q: Optional[str] = Query(None, max_length=100), limit: int = Query(50, ge=1, le=200),
                       principal=Depends(reader), conn=Depends(get_conn)):
        inc.sync(conn, principal.workspace_id)
        sql, args = "SELECT * FROM incidents WHERE workspace_id=?", [principal.workspace_id]
        if status:
            sql, args = sql + " AND status=?", args + [status]
        if classification:
            sql, args = sql + " AND classification=?", args + [classification]
        if q:
            like = f"%{q.lower()}%"
            sql, args = (sql + " AND (LOWER(title) LIKE ? OR LOWER(agent) LIKE ? OR LOWER(COALESCE(tool,'')) LIKE ? OR "
                         "LOWER(error_type) LIKE ? OR LOWER(error_pattern) LIKE ? OR LOWER(classification) LIKE ? OR "
                         "LOWER(COALESCE(owner,'')) LIKE ?)"), args + [like] * 7
        rows = conn.execute(sql + " ORDER BY last_seen DESC, id LIMIT ?", args + [limit]).fetchall()
        return {"items": [incident_summary(r) for r in rows]}

    @app.get("/v1/incidents/{incident_id}", response_model=schemas.IncidentDetail, tags=["incidents"])
    def get_incident(incident_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = incident_or_404(conn, principal, incident_id)
        execution = conn.execute("SELECT * FROM external_executions WHERE id=?", (row["representative_execution_id"],)).fetchone()
        events = inc.load_events(conn, execution["id"])
        point = inc.failure_point(events, inc.verification_failure(conn, execution))
        sandbox = get_sandbox(settings, principal.workspace_id)
        fixtures = inc.build_fixtures(events, execution)
        has_harness = conn.execute("SELECT 1 FROM harnesses WHERE workspace_id=? LIMIT 1", (principal.workspace_id,)).fetchone() is not None
        facts = inc.hypotheses(conn, row, point, events, execution) if point else []
        cases = conn.execute("SELECT * FROM repro_cases WHERE incident_id=? ORDER BY created_at DESC", (row["id"],)).fetchall()
        runs = conn.execute("SELECT * FROM repro_runs WHERE case_id IN (SELECT id FROM repro_cases WHERE incident_id=?) "
                            "ORDER BY created_at DESC LIMIT 10", (row["id"],)).fetchall()
        superseded = {c["id"] for c in cases if conn.execute("SELECT 1 FROM repro_cases WHERE parent_case_id=?", (c["id"],)).fetchone()}
        latest = next((r for r in runs if r["case_id"] not in superseded and r["status"] == "complete" and r["reproduced"] is not None), None)
        if latest is not None:
            reproduced = bool(latest["reproduced"])
            facts.append({"id": "obs-reproduction", "kind": "observed", "confidence": None, "status": "observed",
                          "statement": ("The failure condition was reproduced in an isolated run using the recorded tool responses "
                                        f"(run {latest['id']}). This shows the condition recurs under those inputs; it does not by itself prove the root cause."
                                        if reproduced else
                                        f"The latest isolated run ({latest['id']}) did not reproduce the failure under the recorded tool responses."),
                          "evidence": []})
        timeline = inc.causal_timeline(events, point) if point else []
        return {
            **incident_summary(row), "classification_basis": json.loads(row["classification_basis_json"]),
            "timeline": timeline,
            "expected_vs_actual": {
                "expected": None,
                "actual": {"error_type": row["error_type"], "message": point["message"] if point else "", "tool": row["tool"]},
                "missing_prerequisites": ["A verification contract that states the expected outcome (not yet available): without it the "
                                          "expected result is unknown, so none is shown."]},
            "hypotheses": facts,
            "capabilities": inc.capability_matrix(ingest_chain_ok(conn, execution["id"]), fixtures, has_harness, sandbox.available()),
            "executions": [{"id": r["id"], "external_id": r["external_id"], "status": r["status"], "started_at": r["started_at"]}
                           for r in conn.execute("SELECT x.* FROM external_executions x JOIN incident_executions ie ON ie.execution_id=x.id "
                                                 "WHERE ie.incident_id=? ORDER BY x.started_at DESC LIMIT 25", (row["id"],))],
            "repro_cases": [repro.case_view(conn, c, settings) for c in cases],
            "repro_runs": [{**repro.run_view(r), "superseded": r["case_id"] in superseded} for r in runs],
        }

    @app.patch("/v1/incidents/{incident_id}", response_model=schemas.IncidentSummary, tags=["incidents"])
    def patch_incident(incident_id: str, body: schemas.IncidentPatch, principal=Depends(operator), conn=Depends(get_conn)):
        row = incident_or_404(conn, principal, incident_id)
        changes = {k: v for k, v in body.model_dump().items() if v is not None}
        if not changes:
            raise ApiError("nothing_to_change", 422, "Provide status, owner or severity")
        with tx(conn):
            for column, value in changes.items():
                conn.execute(f"UPDATE incidents SET {column}=?, updated_at=? WHERE id=?", (value, now_iso(), row["id"]))
            audit(conn, principal, "incident.update", row["id"], detail={k: v for k, v in changes.items() if k != "owner"})
        return incident_summary(conn.execute("SELECT * FROM incidents WHERE id=?", (row["id"],)).fetchone())

    @app.post("/v1/harnesses", response_model=schemas.HarnessView, status_code=201, tags=["reproduction"])
    def create_harness(body: schemas.HarnessCreate, principal=Depends(operator), conn=Depends(get_conn)):
        enforce(conn, principal, "harnesses")
        try:
            row, created = repro.register_harness(conn, principal.workspace_id, body.name, body.code)
        except repro.ReproError as exc:
            raise repro_error(exc) from None
        if created:
            with tx(conn):
                audit(conn, principal, "harness.register", row["id"], detail={"name": row["name"], "version": row["version"]})
        return JSONResponse(status_code=201 if created else 200, content=repro.harness_view(row))

    # ------------------------------------------------------------ verification contracts (Phase D)
    def contract_error(exc):
        return ApiError(exc.code, 404 if exc.code == "not_found" else 409 if exc.code == "execution_not_finished" else 422, exc.message)

    def workspace_providers(conn, workspace_id):
        """The deployment's providers, with the workspace's OWN decrypted Stripe test key overlaid when it stored one.
        The plaintext lives only in the returned object for the duration of the request."""
        found = dict(app.state.providers)
        base = found.get("stripe")
        if not settings.shared_provider_credentials:
            # Ledgers are per workspace too: one a workspace is not GRANTED (AGENTFABRIC_LEDGERS=name=path@workspace) does not
            # exist for it, so it can neither verify nor probe another tenant's receipts. Same answer as an unconfigured provider.
            name = conn.execute("SELECT name FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
            name = name["name"] if name else None
            found = {n: p for n, p in found.items() if getattr(p, "kind", None) != "ledger" or name in getattr(p, "grants", ())}
            # Credentials are per workspace. The deployment-wide key is NOT a fallback: one tenant's evaluation must never be
            # verified with, or billed to, another's (or the operator's) credential.
            found["stripe"] = StripeTestProvider(None, base.base_url if base is not None else STRIPE_BASE,
                                                 no_key_reason="this workspace has not stored a Stripe test key (PUT /v1/secrets/stripe_test_key)")
        row = conn.execute("SELECT * FROM workspace_secrets WHERE workspace_id=? AND name='stripe_test_key'", (workspace_id,)).fetchone()
        if row is not None:
            try:
                if vault is None:
                    raise SecretUnreadable("no master key configured")
                key = vault.decrypt(workspace_id, row["name"], row["key_id"], row["ciphertext"])
                found["stripe"] = StripeTestProvider(key, base.base_url if base is not None else STRIPE_BASE, account_id=row["account_id"],
                                                account_verified=bool(row["account_verified"]), workspace_credential=True)
            except SecretUnreadable:
                found["stripe"] = StripeTestProvider(None, base.base_url if base is not None else STRIPE_BASE)  # blocked, never silent
        try:
            found.update(cx.verifier_providers(conn, workspace_id, vault=vault, policy=egress, taken=tuple(found)))
        except Exception:  # a broken connector must never take down evaluation of the built-in providers
            pass
        return found

    def secret_view(row):
        return {"name": row["name"], "kind": row["kind"], "account_id": row["account_id"], "account_verified": bool(row["account_verified"]),
                "key_id": row["key_id"],
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def require_secrets_permission(conn, principal, action, subject):
        if "secrets" not in principal.permissions:
            with tx(conn):
                audit(conn, principal, action, subject, "denied")
            raise AuthError("forbidden", 403)
        if vault is None:
            raise ApiError("secrets_unconfigured", 503, "Secret storage is not configured on this deployment")


    # ------------------------------------------------------------ connectors
    egress = EgressPolicy(allow_private=settings.connector_allow_private)

    def connector_call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except cx.ConnectorError as exc:
            raise ApiError(exc.code, exc.status, exc.message) from None

    @app.post("/v1/connectors/catalog/import", response_model=schemas.ConnectorImportResult, tags=["connectors"])
    def import_connector_catalog(body: schemas.ConnectorImport, principal=Depends(operator), conn=Depends(get_conn)):
        """Validate and record manifests. Importing makes an integration discoverable; it connects nothing."""
        return connector_call(cx.import_catalog, conn, principal.workspace_id, body.entries)

    @app.get("/v1/connectors/catalog", response_model=schemas.ConnectorCatalogList, tags=["connectors"])
    def list_connector_catalog(status: Optional[str] = Query(None, pattern="^(schema_valid|invalid)$"), category: Optional[str] = Query(None, max_length=40),
                               mechanism: Optional[str] = Query(None, max_length=40), q: Optional[str] = Query(None, max_length=60),
                               limit: int = Query(100, ge=1, le=500), principal=Depends(reader), conn=Depends(get_conn)):
        return {"items": cx.list_catalog(conn, principal.workspace_id, status=status, category=category, mechanism=mechanism, q=q, limit=limit),
                "counts": cx.counts(conn, principal.workspace_id)}

    @app.get("/v1/connectors/counts", response_model=schemas.ConnectorCounts, tags=["connectors"])
    def connector_counts(principal=Depends(reader), conn=Depends(get_conn)):
        return cx.counts(conn, principal.workspace_id)

    @app.get("/v1/connectors", response_model=schemas.ConnectorList, tags=["connectors"])
    def list_connectors(principal=Depends(reader), conn=Depends(get_conn)):
        return {"items": cx.list_instances(conn, principal.workspace_id)}

    @app.post("/v1/connectors", response_model=schemas.ConnectorView, status_code=201, tags=["connectors"])
    def create_connector(body: schemas.ConnectorCreate, principal=Depends(operator), conn=Depends(get_conn)):
        """Configure an instance of a schema-valid catalog entry. A credential is write-only and needs the ``secrets`` permission."""
        if body.credential is not None:
            require_secrets_permission(conn, principal, "connector.create", body.name)
        with_audit = connector_call(cx.create_instance, conn, principal.workspace_id, body.model_dump(), vault=vault, policy=egress)
        with tx(conn):
            audit(conn, principal, "connector.create", with_audit["id"], detail={"entry": body.entry_id})
        return with_audit

    @app.post("/v1/connectors/{connector_id}/webhook", response_model=schemas.ConnectorWebhookResult, tags=["connectors"],
              include_in_schema=True)
    async def connector_webhook(connector_id: str, request: Request, conn=Depends(get_conn)):
        """Signed inbound events. No API key: authenticated by HMAC-SHA256 of the exact body in ``X-AgentFabric-Signature``."""
        body = await request.body()
        if len(body) > 1_000_000:
            raise ApiError("payload_too_large", 413, "Webhook bodies are limited to 1 MB")
        result = await run_in_threadpool(connector_call, cx.receive_webhook, conn, connector_id, body,
                                         request.headers.get("x-agentfabric-signature", ""), vault=vault, ingest=ingest_events)
        return {"accepted": result.get("accepted", 0), "duplicates": result.get("duplicates", 0)}

    @app.get("/v1/connectors/{connector_id}", response_model=schemas.ConnectorView, tags=["connectors"])
    def get_connector(connector_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        return connector_call(cx.get_instance, conn, principal.workspace_id, connector_id)

    @app.patch("/v1/connectors/{connector_id}", response_model=schemas.ConnectorView, tags=["connectors"])
    def update_connector(connector_id: str, body: schemas.ConnectorUpdate, principal=Depends(operator), conn=Depends(get_conn)):
        """Change endpoint, credential or expected authority. A real change invalidates verification and grants (back to L1)."""
        if body.credential is not None:
            require_secrets_permission(conn, principal, "connector.update", connector_id)
        result = connector_call(cx.update_instance, conn, principal.workspace_id, connector_id, body.model_dump(), vault=vault, policy=egress)
        with tx(conn):
            audit(conn, principal, "connector.update", connector_id, detail={"config_revision": result["config_revision"]})
        return result

    @app.get("/v1/connectors/{connector_id}/invalidations", response_model=schemas.ConnectorInvalidations, tags=["connectors"])
    def connector_invalidations(connector_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        return {"items": connector_call(cx.invalidations, conn, principal.workspace_id, connector_id)}

    @app.get("/v1/connectors/{connector_id}/observations", response_model=schemas.ConnectorObservations, tags=["connectors"])
    def connector_observations(connector_id: str, after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500),
                               principal=Depends(reader), conn=Depends(get_conn)):
        """Durable records read from the endpoint, with exchange provenance and recomputed integrity. Observations, not verified outcomes."""
        return connector_call(cx.list_observations, conn, principal.workspace_id, connector_id, after=after, limit=limit)

    @app.get("/v1/connectors/{connector_id}/exchanges", response_model=schemas.ConnectorExchanges, tags=["connectors"])
    def connector_exchanges(connector_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        return {"items": connector_call(cx.list_exchanges, conn, principal.workspace_id, connector_id)}

    @app.post("/v1/connectors/{connector_id}/check", response_model=schemas.ConnectorView, tags=["connectors"])
    def check_connector(connector_id: str, principal=Depends(operator), conn=Depends(get_conn)):
        """Run the manifest's health check against the real endpoint and report a diagnosis (policy, network, auth, protocol)."""
        return connector_call(cx.check, conn, principal.workspace_id, connector_id, vault=vault, policy=egress)

    @app.post("/v1/connectors/{connector_id}/pull", response_model=schemas.ConnectorView, tags=["connectors"])
    def pull_connector(connector_id: str, principal=Depends(operator), conn=Depends(get_conn)):
        """L1 Observe: read the declared observe endpoint across pages and count the records. Read-only; confers no authority."""
        return connector_call(cx.pull, conn, principal.workspace_id, connector_id, vault=vault, policy=egress)

    @app.post("/v1/connectors/{connector_id}/verify", response_model=schemas.ConnectorView, tags=["connectors"])
    def verify_connector(connector_id: str, principal=Depends(operator), conn=Depends(get_conn)):
        """L3 probe: ask the provider whose credential this is and compare with the declared account and environment."""
        return connector_call(cx.verify_probe, conn, principal.workspace_id, connector_id, vault=vault, policy=egress)

    @app.post("/v1/connectors/{connector_id}/grant", response_model=schemas.ConnectorView, tags=["connectors"])
    def grant_connector(connector_id: str, body: schemas.ConnectorGrant, principal=Depends(operator), conn=Depends(get_conn)):
        """Grant a capability level. Each level needs its own evidence; observation alone never raises authority."""
        result = connector_call(cx.grant, conn, principal.workspace_id, connector_id, body.level)
        with tx(conn):
            audit(conn, principal, "connector.grant", connector_id, detail={"level": body.level})
        return result

    @app.delete("/v1/connectors/{connector_id}", status_code=204, tags=["connectors"])
    def delete_connector(connector_id: str, principal=Depends(operator), conn=Depends(get_conn)):
        connector_call(cx.get_instance, conn, principal.workspace_id, connector_id)
        with tx(conn):
            conn.execute("DELETE FROM connector_instances WHERE id=? AND workspace_id=?", (connector_id, principal.workspace_id))
            audit(conn, principal, "connector.delete", connector_id)
        return Response(status_code=204)


    # ------------------------------------------------------------ intelligence (evidence relationship model)
    def projected(conn, workspace_id):
        """Reads never run projection (it is write work and can be large); they report how stale the model is."""
        return intel_projection.status(conn, workspace_id)

    @app.post("/v1/intelligence/project", response_model=schemas.IntelProjection, tags=["intelligence"])
    def run_projection(principal=Depends(operator), conn=Depends(get_conn)):
        """Project pending native observations into the relationship model (bounded; call again while ``complete`` is false).
        Operator only: this is the one place projection runs, so ordinary reads cannot trigger expensive writes."""
        return intel_projection.project(conn, principal.workspace_id)

    @app.get("/v1/intelligence/graph", response_model=schemas.IntelGraph, tags=["intelligence"])
    def intelligence_graph(principal=Depends(reader), conn=Depends(get_conn)):
        status = projected(conn, principal.workspace_id)
        return {**intelligence.graph(conn, principal.workspace_id), "projection": status}

    @app.get("/v1/intelligence/traces/{trace_id}/investigation", response_model=schemas.IntelInvestigation, tags=["intelligence"])
    def intelligence_investigation(trace_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        """Evidence-backed diagnosis of one trace: ranked hypotheses with supporting spans, alternatives, uncertainty and next steps."""
        projected(conn, principal.workspace_id)
        result = intelligence.investigate(conn, principal.workspace_id, trace_id.lower())
        if result is None:
            raise ApiError("not_found", 404, "Trace not found")
        result["open_evidence_gaps"] = gap_summary(conn, principal.workspace_id, trace_id.lower())
        return result

    @app.get("/v1/intelligence/changes", response_model=schemas.IntelChanges, tags=["intelligence"])
    def intelligence_changes(service: Optional[str] = Query(None, max_length=128), principal=Depends(reader), conn=Depends(get_conn)):
        """Detected service version changes with predicted impact (reachability), established impact (measured) and targeted regression cases."""
        status = projected(conn, principal.workspace_id)
        return {**intelligence.change_impact(conn, principal.workspace_id, service), "projection": status}

    @app.get("/v1/intelligence/traces/{trace_id}/assurance", response_model=schemas.IntelAssurance, tags=["intelligence"])
    def intelligence_assurance(trace_id: str, binding: Optional[str] = Query(None, max_length=64),
                               principal=Depends(reader), conn=Depends(get_conn)):
        """Observed outcome, evidence completeness, evidence integrity and independently verified outcome, as separate statements.
        The independent outcome comes only from a recorded read made through an explicit verification binding; this route reads no provider."""
        try:
            result = intelligence.assurance(conn, principal.workspace_id, trace_id.lower(), binding_id=binding)
        except vf.VerificationError as exc:
            raise ApiError(exc.code, exc.status, exc.message) from None
        if result is None:
            raise ApiError("not_found", 404, "Trace not found")
        result["open_evidence_gaps"] = gap_summary(conn, principal.workspace_id, trace_id.lower())
        return result

    @app.get("/v1/intelligence/traces/{trace_id}/verification-evidence", response_model=schemas.IntelVerificationEvidenceList, tags=["intelligence"])
    def intelligence_verification_evidence(trace_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        # A trace outside the caller's workspace is indistinguishable from one that does not exist: 404, never an empty 200.
        if conn.execute("SELECT 1 FROM telemetry_traces WHERE workspace_id=? AND trace_id=?", (principal.workspace_id, trace_id.lower())).fetchone() is None:
            raise ApiError("not_found", 404, "Trace not found")
        return {"items": vf.list_evidence(conn, principal.workspace_id, trace_id.lower())}

    def binding_call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except vf.VerificationError as exc:
            raise ApiError(exc.code, exc.status, exc.message) from None

    @app.get("/v1/intelligence/bindings", response_model=schemas.IntelBindingList, tags=["intelligence"])
    def list_verification_bindings(principal=Depends(reader), conn=Depends(get_conn)):
        return {"items": vf.list_bindings(conn, principal.workspace_id)}

    @app.post("/v1/intelligence/bindings", response_model=schemas.IntelBinding, status_code=201, tags=["intelligence"])
    def create_verification_binding(body: schemas.IntelBindingCreate, principal=Depends(operator), conn=Depends(get_conn)):
        """Authorize one connector object as the independent source for traces carrying an identifier attribute. Needs a connector
        that is granted L3 with current authority; the binding stops counting when that authority changes."""
        result = binding_call(vf.create_binding, conn, principal.workspace_id, principal, body.model_dump())
        with tx(conn):
            audit(conn, principal, "verification_binding.create", result["id"], detail={"connector": result["connector_id"], "object": result["object"]})
        return result

    @app.delete("/v1/intelligence/bindings/{binding_id}", status_code=204, tags=["intelligence"])
    def delete_verification_binding(binding_id: str, principal=Depends(operator), conn=Depends(get_conn)):
        binding_call(vf.delete_binding, conn, principal.workspace_id, binding_id)
        with tx(conn):
            audit(conn, principal, "verification_binding.delete", binding_id)
        return Response(status_code=204)

    def gap_call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except eg.GapError as exc:
            raise ApiError(exc.code, exc.status, exc.message) from None

    def gap_summary(conn, workspace_id, trace_id):
        computed = eg.compute(conn, workspace_id, trace_id)
        return [{"kind": g["kind"], "blocks": g["blocks"]} for g in computed[0]["gaps"]] if computed else []

    @app.get("/v1/intelligence/traces/{trace_id}/evidence-gaps", response_model=schemas.IntelEvidenceGapReport, tags=["intelligence"])
    def intelligence_evidence_gaps(trace_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        """What the stored evidence cannot establish, which conclusion each gap blocks, and a *proposed* read-only verification plan.
        Read-only: nothing is saved, authorized or run. The report abstains when no authorized source can resolve a blocking gap."""
        computed = eg.compute(conn, principal.workspace_id, trace_id.lower())
        if computed is None:
            raise ApiError("not_found", 404, "Trace not found")
        report, steps = computed
        return {**report, "plan": eg.proposed_plan(steps)}

    @app.post("/v1/intelligence/traces/{trace_id}/verification-plans", response_model=schemas.IntelVerificationPlan, status_code=201, tags=["intelligence"])
    def create_verification_plan(trace_id: str, principal=Depends(operator), conn=Depends(get_conn)):
        """Save the proposed plan (pinned to the trace snapshot, expires in 24 h). Saving authorizes nothing."""
        result = gap_call(eg.create_plan, conn, principal.workspace_id, principal, trace_id.lower())
        with tx(conn):
            audit(conn, principal, "verification_plan.create", result["plan"]["plan_id"], detail={"trace": result["trace_id"], "steps": len(result["plan"]["steps"])})
        return result

    @app.get("/v1/intelligence/verification-plans/{plan_id}", response_model=schemas.IntelVerificationPlan, tags=["intelligence"])
    def get_verification_plan(plan_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        return gap_call(eg.get_plan, conn, principal.workspace_id, plan_id)

    @app.post("/v1/intelligence/verification-plans/{plan_id}/steps/{step_id}/approve", response_model=schemas.IntelVerificationPlan, tags=["intelligence"])
    def approve_verification_step(plan_id: str, step_id: str, principal=Depends(operator), conn=Depends(get_conn)):
        """Approve exactly this read-only step for one hour. Authority is re-checked now and again at execution."""
        try:
            result = eg.approve_step(conn, principal.workspace_id, principal, plan_id, step_id)
        except eg.GapError as exc:
            with tx(conn):
                audit(conn, principal, "verification_step.approve", step_id, "denied", detail={"reason": exc.code})
            raise ApiError(exc.code, exc.status, exc.message) from None
        with tx(conn):
            audit(conn, principal, "verification_step.approve", step_id, detail={"plan": plan_id})
        return result

    @app.post("/v1/intelligence/verification-plans/{plan_id}/steps/{step_id}/execute", response_model=schemas.IntelVerificationPlan, tags=["intelligence"])
    def execute_verification_step(plan_id: str, step_id: str, principal=Depends(operator), conn=Depends(get_conn)):
        """Run one approved read-only step; the result is recorded as new evidence. Idempotent: it never reads the provider twice."""
        try:
            result = eg.execute_step(conn, principal.workspace_id, principal, plan_id, step_id, workspace_providers(conn, principal.workspace_id))
        except eg.GapError as exc:
            with tx(conn):
                audit(conn, principal, "verification_step.execute", step_id, "denied", detail={"reason": exc.code})
            raise ApiError(exc.code, exc.status, exc.message) from None
        if not result.get("already_executed"):
            with tx(conn):
                audit(conn, principal, "verification_step.execute", step_id, detail={"plan": plan_id})
        return result

    @app.get("/v1/intelligence/optimization", response_model=schemas.IntelOptimization, tags=["intelligence"])
    def intelligence_optimization(principal=Depends(reader), conn=Depends(get_conn)):
        status = projected(conn, principal.workspace_id)
        return {**intelligence.optimization(conn, principal.workspace_id), "projection": status}

    @app.get("/v1/secrets", response_model=schemas.SecretList, tags=["secrets"])
    def list_secrets(principal=Depends(operator), conn=Depends(get_conn)):
        """Names and metadata only. A secret's value can be written but never read back."""
        rows = conn.execute("SELECT * FROM workspace_secrets WHERE workspace_id=? ORDER BY name", (principal.workspace_id,)).fetchall()
        return {"items": [secret_view(r) for r in rows], "configured": vault is not None}

    @app.put("/v1/secrets/{name}", response_model=schemas.SecretView, tags=["secrets"])
    def put_secret(name: str, body: schemas.SecretPut, principal=Depends(operator), conn=Depends(get_conn)):
        """Create or replace an encrypted secret. Needs the ``secrets`` permission (granted only by the host CLI)."""
        require_secrets_permission(conn, principal, "secret.put", name)
        if name != body.kind:
            raise ApiError("invalid_name", 422, "The secret name must equal its kind")
        if not TEST_KEY.match(body.value):
            raise ApiError("live_key_refused", 422, "Only Stripe TEST-mode keys (sk_test_ or rk_test_) can be stored")
        existing = conn.execute("SELECT 1 FROM workspace_secrets WHERE workspace_id=? AND name=?", (principal.workspace_id, name)).fetchone()
        if existing is None:
            enforce(conn, principal, "secrets")
        # Establish the account INDEPENDENTLY: the provider says whose credential this is. An operator-supplied account id is only a
        # claim to compare against it, never the source of truth.
        probe = StripeTestProvider(body.value, (app.state.providers.get("stripe") or StripeTestProvider()).base_url).verify_account()
        account, verified = body.account_id, False
        if probe["status"] == "ok":
            if body.account_id and body.account_id != probe["account"]:
                with tx(conn):
                    audit(conn, principal, "secret.put", name, "denied", detail={"reason": "account_mismatch"})
                raise ApiError("provider_account_mismatch", 422, "The provider says this credential belongs to a different account than the one stated")
            account, verified = probe["account"], True
        elif probe["reason"] == "provider_auth_rejected":
            raise ApiError("credential_rejected_by_provider", 422, "The provider rejected this credential")
        key_id, blob = vault.encrypt(principal.workspace_id, name, body.value)
        stamp = now_iso()
        with tx(conn):
            conn.execute("INSERT INTO workspace_secrets(id,workspace_id,name,kind,key_id,ciphertext,created_at,updated_at,account_id,account_verified,"
                         "account_verified_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(workspace_id,name) DO UPDATE SET kind=excluded.kind, "
                         "key_id=excluded.key_id, ciphertext=excluded.ciphertext, updated_at=excluded.updated_at, account_id=excluded.account_id, "
                         "account_verified=excluded.account_verified, account_verified_at=excluded.account_verified_at",
                         (new_id("sec"), principal.workspace_id, name, body.kind, key_id, blob, stamp, stamp, account, int(verified),
                          stamp if verified else None))
            audit(conn, principal, "secret.put", name, detail={"key_id": key_id})
        return secret_view(conn.execute("SELECT * FROM workspace_secrets WHERE workspace_id=? AND name=?",
                                        (principal.workspace_id, name)).fetchone())

    @app.delete("/v1/secrets/{name}", status_code=204, tags=["secrets"])
    def delete_secret(name: str, principal=Depends(operator), conn=Depends(get_conn)):
        require_secrets_permission(conn, principal, "secret.delete", name)
        with tx(conn):
            n = conn.execute("DELETE FROM workspace_secrets WHERE workspace_id=? AND name=?", (principal.workspace_id, name)).rowcount
            if n:
                audit(conn, principal, "secret.delete", name)
        if not n:
            raise ApiError("not_found", 404, "Secret not found")

    # ------------------------------------------------------------ mediated effect dispatch
    @app.exception_handler(disp.DispatchError)
    async def _dispatch_error(request, exc):
        return _err(request, exc.status, exc.code, exc.message)

    @app.exception_handler(jobs.StaleLease)
    async def _lease_lost(request, exc):
        return _err(request, 409, "lease_lost", "The job no longer belongs to this worker (expired, reassigned or another epoch)")

    @app.exception_handler(jobs.JobCancelled)
    async def _job_cancelled(request, exc):
        return _err(request, 409, "job_cancelled", "Cancellation was requested for this job; do not dispatch")

    @app.exception_handler(ex.ExecError)
    async def _exec_error(request, exc):
        return _err(request, exc.status, exc.code, exc.message)

    # ------------------------------------------------------------ external-runner protocol
    def runner_auth(conn, principal, token, claim, require_lease=True):
        return ex.authorize(conn, settings.execution_secret, principal.workspace_id, token, claim.job_id, claim.worker_id, claim.lease_epoch, require_lease)

    @app.post("/v1/executions/admit", response_model=schemas.AdmissionView, tags=["executions"])
    def admit_execution(body: schemas.ExecutionAdmit, principal=Depends(operator), conn=Depends(get_conn),
                        token: Optional[str] = Header(default=None, alias="X-Execution-Token")):
        """Pin the runner incarnation (and, once, the deadline) for this exact claim. A different incarnation for the same
        claim is refused. The runner cannot change job state; Python remains the only authority."""
        runner_auth(conn, principal, token, body)
        row = ex.admit(conn, principal.workspace_id, body.job_id, body.worker_id, body.lease_epoch, body.incarnation, body.deadline_seconds,
                       default_seconds=settings.default_deadline_seconds, max_seconds=settings.max_deadline_seconds,
                       allow_unbounded=settings.allow_unbounded_execution)
        with tx(conn):
            audit(conn, principal, "execution.admit", body.job_id, detail={"incarnation": body.incarnation})
        return ex.admission_view(row)

    @app.get("/v1/executions/{job_id}/state", response_model=schemas.ExecutionState, tags=["executions"])
    def execution_state(job_id: str, worker_id: str = Query(..., max_length=96), lease_epoch: int = Query(..., ge=1),
                        principal=Depends(operator), conn=Depends(get_conn),
                        token: Optional[str] = Header(default=None, alias="X-Execution-Token")):
        """Authoritative, read-only: lease, cancellation, deadline and admission. Stop when ``proceed`` is false."""
        job = ex.authorize(conn, settings.execution_secret, principal.workspace_id, token, job_id, worker_id, lease_epoch)
        return ex.state(conn, principal.workspace_id, job)

    @app.post("/v1/executions/facts", response_model=schemas.FactsView, status_code=201, tags=["executions"])
    def record_execution_facts(body: schemas.FactsCreate, principal=Depends(operator), conn=Depends(get_conn),
                               token: Optional[str] = Header(default=None, alias="X-Execution-Token")):
        """Append an immutable observation (exit status, resources, host attestation). Evidence about the execution, never an outcome."""
        runner_auth(conn, principal, token, body, require_lease=False)
        row, created = ex.record_facts(conn, principal.workspace_id, body.job_id, body.worker_id, body.lease_epoch, body.incarnation, body.kind, body.facts)
        return JSONResponse(status_code=201 if created else 200, content=ex.facts_view(row))

    @app.post("/v1/artifacts/intents", response_model=schemas.ArtifactIntentView, status_code=201, tags=["artifacts"])
    def create_artifact_intent(body: schemas.ArtifactIntentCreate, principal=Depends(operator), conn=Depends(get_conn),
                               token: Optional[str] = Header(default=None, alias="X-Execution-Token")):
        """Announce an artifact (sha256, size, manifest) bound to this execution BEFORE uploading it."""
        runner_auth(conn, principal, token, body)
        row = ex.create_intent(conn, principal.workspace_id, body.job_id, body.worker_id, body.lease_epoch, body.incarnation, body.kind,
                               body.sha256, body.size, body.manifest.model_dump(), settings.max_artifact_bytes)
        return JSONResponse(status_code=201, content=ex.intent_view(row))

    @app.put("/v1/artifacts/intents/{intent_id}/content", response_model=schemas.ArtifactIntentView, tags=["artifacts"])
    async def upload_artifact_content(intent_id: str, request: Request, job_id: str = Query(..., max_length=64),
                                      worker_id: str = Query(..., max_length=96), lease_epoch: int = Query(..., ge=1),
                                      incarnation: str = Query(..., max_length=96), principal=Depends(operator), conn=Depends(get_conn),
                                      token: Optional[str] = Header(default=None, alias="X-Execution-Token")):
        """Upload the bytes (application/octet-stream). They are streamed to a temporary file, checked against the announced
        size and SHA-256, and only then published atomically under their content address. Registration is a separate step."""
        import tempfile as _tf
        from starlette.concurrency import run_in_threadpool
        limit = settings.max_artifact_bytes

        def prepare():
            ex.authorize(conn, settings.execution_secret, principal.workspace_id, token, job_id, worker_id, lease_epoch)
            intent = ex.get_intent(conn, principal.workspace_id, intent_id)
            ex.bind_check(intent, job_id, worker_id, lease_epoch, incarnation)
            ex.require_publication_open(conn, job_id)
            return intent
        intent = await run_in_threadpool(prepare)
        if intent["status"] != "pending":
            raise ex.ExecError("not_pending", f"the artifact intent is {intent['status']}", 409)
        total = 0
        with _tf.NamedTemporaryFile(dir=settings.data_dir, delete=False) as handle:
            path = handle.name
            try:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > min(limit, intent["size"]):
                        raise ex.ExecError("content_mismatch", "more bytes than announced", 422)
                    handle.write(chunk)
            except BaseException:
                handle.close()
                os.unlink(path)
                raise
        try:
            await run_in_threadpool(prepare)  # Stream time may consume the claim/deadline.
            await run_in_threadpool(ex.store_content, conn.files, intent, path)
            await run_in_threadpool(prepare)  # Store I/O is not atomic with the DB clock; late bytes remain unregistered.
        finally:
            os.unlink(path)
        return ex.intent_view(intent)

    @app.post("/v1/artifacts/intents/{intent_id}/register", response_model=schemas.ArtifactView, tags=["artifacts"])
    def register_artifact(intent_id: str, body: schemas.ArtifactRegister, principal=Depends(operator), conn=Depends(get_conn),
                          token: Optional[str] = Header(default=None, alias="X-Execution-Token")):
        """Verify the STORED bytes (hash, size, manifest, safe extraction), then register in one transaction fenced by the claim.
        Idempotent. Missing bytes: 409 artifact_missing (retry after publishing). Corrupt bytes: 422 and the intent is rejected."""
        runner_auth(conn, principal, token, body)
        ex.require_admission(conn, body.job_id, body.lease_epoch, body.incarnation)
        row = ex.register(conn, conn.files, intent_id, principal.workspace_id, body.job_id, body.worker_id, body.lease_epoch, body.incarnation)
        with tx(conn):
            audit(conn, principal, "artifact.register", row["id"], detail={"sha256": row["sha256"], "kind": row["kind"]})
        return ex.artifact_view(row)

    @app.get("/v1/artifacts", response_model=schemas.ArtifactList, tags=["artifacts"])
    def list_artifacts(job_id: Optional[str] = Query(None, max_length=64), principal=Depends(reader), conn=Depends(get_conn)):
        sql, args = "SELECT * FROM registered_artifacts WHERE workspace_id=?", [principal.workspace_id]
        if job_id:
            sql, args = sql + " AND job_id=?", args + [job_id]
        return {"items": [ex.artifact_view(r) for r in conn.execute(sql + " ORDER BY registered_at DESC LIMIT 100", args).fetchall()]}

    @app.get("/v1/artifacts/{artifact_id}", response_model=schemas.ArtifactView, tags=["artifacts"])
    def get_artifact(artifact_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = conn.execute("SELECT * FROM registered_artifacts WHERE id=? AND workspace_id=?", (artifact_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Artifact not found")
        return ex.artifact_view(row)

    @app.get("/v1/artifacts/{artifact_id}/content", tags=["artifacts"], response_class=FileResponse,
             responses={200: {"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}, "description": "Verified immutable bundle"}})
    def download_artifact(artifact_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        """Read from the authoritative store and recheck integrity before serving any bytes."""
        import tempfile
        from fastapi.responses import FileResponse
        from starlette.background import BackgroundTask
        row = conn.execute("SELECT * FROM registered_artifacts WHERE id=? AND workspace_id=?",
                           (artifact_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Artifact not found")
        handle = tempfile.NamedTemporaryFile(dir=settings.data_dir, prefix="download-", delete=False)
        path = handle.name
        handle.close()
        try:
            conn.files.store.get_to(principal.workspace_id, row["sha256"], path)
            if os.stat(path).st_size != row["size"]:
                raise ArtifactCorrupt("stored artifact size changed")
            return FileResponse(path, media_type="application/octet-stream",
                                filename=f"artifact-{row['sha256']}.tar", background=BackgroundTask(os.unlink, path))
        except BaseException:
            os.unlink(path)
            raise

    @app.post("/v1/dispatch/begin", response_model=schemas.DispatchDecision, tags=["dispatch"])
    def dispatch_begin(body: schemas.DispatchBegin, principal=Depends(operator), conn=Depends(get_conn),
                       token: Optional[str] = Header(default=None, alias="X-Execution-Token")):
        """Durable intent BEFORE a provider call. One transaction re-validates the lease on the database clock, refuses a
        cancelled job, redeems a single-use authorization for exactly these arguments and commits the intent. Dispatch only
        when ``decision`` is ``dispatch``; ``replay`` returns the recorded receipt. An unresolved earlier attempt is refused.
        The caller must present the claim's execution token and be the ADMITTED runner incarnation."""
        ex.authorize(conn, settings.execution_secret, principal.workspace_id, token, body.job_id, body.worker_id, body.lease_epoch)
        ex.require_admission(conn, body.job_id, body.lease_epoch, body.incarnation)
        began = disp.begin(conn, principal.workspace_id, op_id=body.op_id, job_id=body.job_id, worker_id=body.worker_id,
                           lease_epoch=body.lease_epoch, tool=body.tool, provider=body.provider, environment=body.environment,
                           args=body.args, authorization_id=body.authorization_id, incarnation=body.incarnation)
        with tx(conn):
            audit(conn, principal, "dispatch.begin", began["intent"]["id"], detail={"decision": began["decision"]})
        return {"decision": began["decision"], "intent": disp.view(began["intent"], disp.attempts_of(conn, began["intent"]["id"]))}

    @app.post("/v1/dispatch/{intent_id}/complete", response_model=schemas.EffectIntentView, tags=["dispatch"])
    def dispatch_complete(intent_id: str, body: schemas.DispatchComplete, principal=Depends(operator), conn=Depends(get_conn),
                          token: Optional[str] = Header(default=None, alias="X-Execution-Token")):
        """Record what actually happened for ONE attempt (``attempt_id`` is mandatory). Always recorded, flagged
        ``stale_completion`` if the lease was lost meanwhile; authenticity (the execution token) is still required."""
        ex.authorize(conn, settings.execution_secret, principal.workspace_id, token, body.job_id, body.worker_id, body.lease_epoch, require_lease=False)
        ex.require_admission(conn, body.job_id, body.lease_epoch, body.incarnation)
        row = disp.complete(conn, principal.workspace_id, intent_id, body.outcome, body.receipt,
                            job_id=body.job_id, worker_id=body.worker_id, lease_epoch=body.lease_epoch, attempt_id=body.attempt_id,
                            incarnation=body.incarnation)
        with tx(conn):
            audit(conn, principal, "dispatch.complete", intent_id, detail={"outcome": body.outcome, "stale": bool(row["stale_completion"]),
                                                                           "attempt": body.attempt_id})
        return disp.view(row, disp.attempts_of(conn, intent_id))

    @app.get("/v1/dispatch/intents", response_model=schemas.EffectIntentList, tags=["dispatch"])
    def dispatch_intents(status: Optional[str] = Query(None, pattern="^(intent|succeeded|failed|not_applied|uncertain)$"),
                         principal=Depends(reader), conn=Depends(get_conn)):
        sql, args = "SELECT * FROM effect_intents WHERE workspace_id=?", [principal.workspace_id]
        if status:
            sql, args = sql + " AND status=?", args + [status]
        rows = conn.execute(sql + " ORDER BY created_at DESC, id DESC LIMIT 100", args).fetchall()
        return {"items": [disp.view(r) for r in rows]}

    @app.post("/v1/dispatch/{intent_id}/resolve", response_model=schemas.EffectIntentView, tags=["dispatch"])
    def dispatch_resolve(intent_id: str, body: schemas.DispatchResolve, principal=Depends(operator), conn=Depends(get_conn)):
        """An authorised (``reconcile`` permission), attributed decision about an unresolved effect, cross-checked against
        the provider's own record when it can be queried. Never overrides an effect that already has an outcome."""
        row = disp.resolve(conn, principal, intent_id, body.outcome, body.evidence, body.note, workspace_providers(conn, principal.workspace_id),
                            settings.dispatch_quiescence_seconds, body.risk_acceptance.model_dump() if body.risk_acceptance else None)
        with tx(conn):
            audit(conn, principal, "dispatch.resolve", intent_id, detail={"outcome": body.outcome})
        return disp.view(row, disp.attempts_of(conn, intent_id))

    @app.get("/v1/providers", response_model=schemas.ProviderStatusList, tags=["contracts"])
    def provider_status(principal=Depends(reader), conn=Depends(get_conn)):
        return {"items": [{"name": n, **p.status()} for n, p in sorted(workspace_providers(conn, principal.workspace_id).items())]}

    @app.post("/v1/contracts", response_model=schemas.ContractView, status_code=201, tags=["contracts"])
    def create_contract(body: schemas.ContractCreate, principal=Depends(operator), conn=Depends(get_conn)):
        enforce(conn, principal, "contracts")
        try:
            row, created = cs.register(conn, principal.workspace_id, body.name, body.spec)
        except ctr.ContractError as exc:
            raise contract_error(exc) from None
        if created:
            with tx(conn):
                audit(conn, principal, "contract.register", row["id"], detail={"name": row["name"], "version": row["version"]})
        return JSONResponse(status_code=201 if created else 200, content=cs.view(row))

    @app.get("/v1/contracts", response_model=schemas.ContractList, tags=["contracts"])
    def list_contracts(principal=Depends(reader), conn=Depends(get_conn)):
        rows = conn.execute("SELECT * FROM contracts WHERE workspace_id=? ORDER BY name, version DESC", (principal.workspace_id,)).fetchall()
        return {"items": [cs.view(r, with_spec=False) for r in rows]}

    @app.get("/v1/contracts/{contract_id}", response_model=schemas.ContractView, tags=["contracts"])
    def get_contract(contract_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        try:
            return cs.view(cs.get(conn, principal.workspace_id, contract_id))
        except ctr.ContractError as exc:
            raise contract_error(exc) from None

    @app.post("/v1/contracts/{contract_id}/evaluations", response_model=schemas.ContractEvaluationView, status_code=201, tags=["contracts"])
    def evaluate_contract(contract_id: str, body: schemas.ContractEvaluate, principal=Depends(operator), conn=Depends(get_conn)):
        try:
            row = cs.get(conn, principal.workspace_id, contract_id)
            return cs.evaluate_execution(conn, principal.workspace_id, row, body.execution_id, workspace_providers(conn, principal.workspace_id))
        except ctr.ContractError as exc:
            raise contract_error(exc) from None

    @app.get("/v1/contract-evaluations/{evaluation_id}", response_model=schemas.ContractEvaluationView, tags=["contracts"])
    def get_contract_evaluation(evaluation_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = conn.execute("SELECT * FROM contract_evaluations WHERE id=? AND workspace_id=?", (evaluation_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Evaluation not found")
        return cs.evaluation_view(row)

    @app.post("/v1/contracts/{contract_id}/paired-trials", response_model=schemas.PairedTrialsView, tags=["contracts"])
    def contract_paired_trials(contract_id: str, body: schemas.PairedTrialsRequest, principal=Depends(operator), conn=Depends(get_conn)):
        try:
            row = cs.get(conn, principal.workspace_id, contract_id)
            return cs.paired_trials(conn, principal.workspace_id, row, body.baseline_execution_ids,
                                    body.candidate_execution_ids, workspace_providers(conn, principal.workspace_id), body.min_pairs)
        except ctr.ContractError as exc:
            raise contract_error(exc) from None

    # ------------------------------------------------------------ release assurance (Phase E)
    def release_error(exc):
        status = {"not_found": 404}.get(exc.code, getattr(exc, "status", 422))
        return ApiError(exc.code, status, exc.message)

    def version_or_404(conn, principal, version_id):
        row = conn.execute("SELECT * FROM agent_versions WHERE id=? AND workspace_id=?", (version_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Agent version not found")
        return row

    @app.post("/v1/agent-versions", response_model=schemas.AgentVersionView, status_code=201, tags=["release"])
    def create_agent_version(body: schemas.AgentVersionCreate, principal=Depends(operator), conn=Depends(get_conn)):
        enforce(conn, principal, "agent_versions")
        try:
            row, created = rel.register_version(conn, principal.workspace_id, body.agent, body.revision, body.commit_sha,
                                                body.config_digest, body.artifact_digest, body.label)
        except rel.ReleaseError as exc:
            raise release_error(exc) from None
        if created:
            with tx(conn):
                audit(conn, principal, "agent_version.register", row["id"], detail={"agent": row["agent"], "revision": row["revision"]})
        return JSONResponse(status_code=201 if created else 200, content=rel.version_view(row))

    @app.get("/v1/agent-versions", response_model=schemas.AgentVersionList, tags=["release"])
    def list_agent_versions(principal=Depends(reader), conn=Depends(get_conn)):
        rows = conn.execute("SELECT * FROM agent_versions WHERE workspace_id=? ORDER BY agent, created_at DESC", (principal.workspace_id,)).fetchall()
        return {"items": [rel.version_view(r) for r in rows]}

    @app.post("/v1/suites", response_model=schemas.SuiteView, status_code=201, tags=["release"])
    def create_suite(body: schemas.SuiteCreate, principal=Depends(operator), conn=Depends(get_conn)):
        enforce(conn, principal, "suites")
        try:
            row, created = rel.register_suite(conn, principal.workspace_id, body.name, body.spec)
        except rel.ReleaseError as exc:
            raise release_error(exc) from None
        if created:
            with tx(conn):
                audit(conn, principal, "suite.register", row["id"], detail={"name": row["name"], "version": row["version"]})
        return JSONResponse(status_code=201 if created else 200, content=rel.suite_view(row))

    @app.get("/v1/suites", response_model=schemas.SuiteList, tags=["release"])
    def list_suites(principal=Depends(reader), conn=Depends(get_conn)):
        rows = conn.execute("SELECT * FROM suites WHERE workspace_id=? ORDER BY name, version DESC", (principal.workspace_id,)).fetchall()
        return {"items": [rel.suite_view(r) for r in rows]}

    @app.post("/v1/release-checks", response_model=schemas.ReleaseCheckView, status_code=201, tags=["release"])
    def create_release_check(body: schemas.ReleaseCheckCreate, principal=Depends(operator), conn=Depends(get_conn)):
        suite = conn.execute("SELECT * FROM suites WHERE id=? AND workspace_id=?", (body.suite_id, principal.workspace_id)).fetchone()
        if suite is None:
            raise ApiError("not_found", 404, "Suite not found")
        candidate = version_or_404(conn, principal, body.candidate_version_id)
        baseline = version_or_404(conn, principal, body.baseline_version_id) if body.baseline_version_id else None
        if baseline is not None and baseline["agent"] != candidate["agent"]:
            raise ApiError("invalid_pair", 422, "Baseline and candidate must be versions of the same agent")
        try:
            return rel.create_check(conn, principal.workspace_id, suite, candidate, baseline, workspace_providers(conn, principal.workspace_id))
        except (rel.ReleaseError, ctr.ContractError) as exc:
            raise release_error(exc) from None

    @app.get("/v1/release-checks/{check_id}", response_model=schemas.ReleaseCheckView, tags=["release"])
    def get_release_check(check_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = conn.execute("SELECT * FROM release_checks WHERE id=? AND workspace_id=?", (check_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Release check not found")
        return rel.check_view(conn, row)

    # ------------------------------------------------------------ runtime governance (Phase F)
    actor = require("ingest", "operator")

    def action_error(exc):
        return ApiError(exc.code, exc.status, exc.message)

    @app.post("/v1/action-policies", response_model=schemas.ActionPolicyView, status_code=201, tags=["governance"])
    def create_action_policy(body: schemas.ActionPolicyCreate, principal=Depends(operator), conn=Depends(get_conn)):
        enforce(conn, principal, "action_policies")
        try:
            row, created = act.register_policy(conn, principal.workspace_id, body.name, body.spec)
        except act.ActionError as exc:
            raise action_error(exc) from None
        if created:
            with tx(conn):
                audit(conn, principal, "action_policy.register", row["id"], detail={"name": row["name"], "version": row["version"]})
        return JSONResponse(status_code=201 if created else 200, content=act.policy_view(row))

    @app.get("/v1/action-policies", response_model=schemas.ActionPolicyList, tags=["governance"])
    def list_action_policies(principal=Depends(reader), conn=Depends(get_conn)):
        rows = conn.execute("SELECT * FROM action_policies WHERE workspace_id=? ORDER BY name, version DESC", (principal.workspace_id,)).fetchall()
        return {"items": [act.policy_view(r, with_spec=False) for r in rows]}

    @app.get("/v1/action-policies/{policy_id}", response_model=schemas.ActionPolicyView, tags=["governance"])
    def get_action_policy(policy_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = conn.execute("SELECT * FROM action_policies WHERE id=? AND workspace_id=?", (policy_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Policy not found")
        return act.policy_view(row)

    @app.post("/v1/action-requests", response_model=schemas.ActionRequestView, status_code=201, tags=["governance"])
    def create_action_request(body: schemas.ActionRequestCreate, principal=Depends(actor), key=Depends(idem), conn=Depends(get_conn)):
        """Ask whether an action may be performed. The answer is allowed, denied or pending (needs a human)."""
        enforce(conn, principal, "action_requests")
        policy = conn.execute("SELECT * FROM action_policies WHERE id=? AND workspace_id=?", (body.policy_id, principal.workspace_id)).fetchone()
        if policy is None:
            raise ApiError("not_found", 404, "Policy not found")
        try:
            row, created = act.create_request(conn, principal, policy, body.tool, body.environment, body.args, body.execution_ref, key, body.provider)
        except act.ActionError as exc:
            raise action_error(exc) from None
        if created:
            with tx(conn):
                audit(conn, principal, "action.request", row["id"], detail={"tool": row["tool"], "environment": row["environment"],
                                                                           "status": row["status"], "rule": row["rule_id"]})
        return JSONResponse(status_code=201 if created else 200, content=act.view(row))

    @app.get("/v1/action-requests", response_model=schemas.ActionRequestList, tags=["governance"])
    def list_action_requests(status: Optional[str] = Query(None, pattern="^(allowed|denied|pending|approved|rejected|expired|consumed)$"),
                             limit: int = Query(50, ge=1, le=200), principal=Depends(reader), conn=Depends(get_conn)):
        with tx(conn):
            act._expire(conn, principal.workspace_id)
        sql, args = "SELECT * FROM action_requests WHERE workspace_id=?", [principal.workspace_id]
        if status:
            sql, args = sql + " AND status=?", args + [status]
        rows = conn.execute(sql + " ORDER BY created_at DESC LIMIT ?", (*args, limit)).fetchall()
        return {"items": [act.view(r) for r in rows]}

    @app.get("/v1/action-requests/{request_id}", response_model=schemas.ActionRequestView, tags=["governance"])
    def get_action_request(request_id: str, principal=Depends(require("viewer", "operator", "ingest")), conn=Depends(get_conn)):
        try:
            row = act.get(conn, principal.workspace_id, request_id)
        except act.ActionError as exc:
            raise action_error(exc) from None
        if principal.role == "ingest" and row["requested_by"] != principal.key_id:
            raise ApiError("not_found", 404, "Action request not found")  # an agent sees only its own requests
        return act.view(row)

    @app.post("/v1/action-requests/{request_id}/decision", response_model=schemas.ActionRequestView, tags=["governance"])
    def decide_action_request(request_id: str, body: schemas.ActionDecision, principal=Depends(operator), conn=Depends(get_conn)):
        try:
            row = act.decide(conn, principal, request_id, body.decision, body.note)
        except act.ActionError as exc:
            with tx(conn):
                audit(conn, principal, "action.decision", request_id, "denied", detail={"code": exc.code})
            raise action_error(exc) from None
        with tx(conn):
            audit(conn, principal, "action.decision", request_id, detail={"decision": body.decision})
        return act.view(row)

    @app.post("/v1/action-requests/{request_id}/consume", response_model=schemas.ActionRequestView, tags=["governance"])
    def consume_action_request(request_id: str, body: schemas.ActionConsume, principal=Depends(actor), conn=Depends(get_conn)):
        """Redeem an authorization once, for exactly the arguments that were authorized."""
        try:
            row = act.consume(conn, principal, request_id, body.args)
        except act.ActionError as exc:
            with tx(conn):
                audit(conn, principal, "action.consume", request_id, "denied", detail={"code": exc.code})
            raise action_error(exc) from None
        with tx(conn):
            audit(conn, principal, "action.consume", request_id)
        return act.view(row)

    @app.get("/v1/runs/{run_id}/uncertain-effects", response_model=schemas.UncertainEffects, tags=["governance"])
    def run_uncertain_effects(run_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = run_or_404(conn, principal, run_id)
        items = rec.uncertain_effects(ev.spec_from_row(conn, row)) if row["journal_path"] and row["completed_at"] else []
        done = conn.execute("SELECT * FROM reconciliations WHERE run_id=? ORDER BY created_at", (run_id,)).fetchall()
        return {"items": [{**i, "reconciled": any(d["step_id"] == i["step_id"] and d["effect_key"] == i["effect_key"] for d in done)} for i in items],
                "reconciled": [rec.view(d) for d in done]}

    @app.post("/v1/runs/{run_id}/reconcile", response_model=schemas.ReconciliationView, status_code=201, tags=["governance"])
    def reconcile_run(run_id: str, body: schemas.ReconcileCreate, principal=Depends(operator), conn=Depends(get_conn)):
        row = run_or_404(conn, principal, run_id)
        try:
            made = rec.reconcile(conn, principal, row, body.step_id, body.outcome, body.evidence, body.note)
        except rec.ReconcileError as exc:
            with tx(conn):
                audit(conn, principal, "run.reconcile", run_id, "denied", detail={"code": exc.code, "step": body.step_id})
            raise ApiError(exc.code, exc.status, exc.message) from None
        with tx(conn):
            audit(conn, principal, "run.reconcile", run_id, detail={"step": body.step_id, "outcome": body.outcome,
                                                                    "evidence_source": body.evidence.get("source")})
        return rec.view(made)

    @app.get("/v1/harnesses", response_model=schemas.HarnessList, tags=["reproduction"])
    def list_harnesses(principal=Depends(reader), conn=Depends(get_conn)):
        rows = conn.execute("SELECT * FROM harnesses WHERE workspace_id=? ORDER BY name, version DESC", (principal.workspace_id,)).fetchall()
        return {"items": [repro.harness_view(r) for r in rows]}

    @app.get("/v1/harnesses/{harness_id}", response_model=schemas.HarnessView, tags=["reproduction"])
    def get_harness(harness_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = conn.execute("SELECT * FROM harnesses WHERE id=? AND workspace_id=?", (harness_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Harness not found")
        return repro.harness_view(row, with_code=True)

    @app.post("/v1/incidents/{incident_id}/repro-cases", response_model=schemas.ReproCaseView, status_code=201, tags=["reproduction"])
    def create_repro_case(incident_id: str, body: schemas.ReproCaseCreate, principal=Depends(operator), conn=Depends(get_conn)):
        enforce(conn, principal, "repro_cases")
        row = incident_or_404(conn, principal, incident_id)
        try:
            case = repro.create_case(conn, principal.workspace_id, row, body.name, body.harness_id)
        except repro.ReproError as exc:
            raise repro_error(exc) from None
        with tx(conn):
            audit(conn, principal, "repro_case.create", case["id"], detail={"incident": row["id"]})
        return repro.case_view(conn, case, settings)

    def case_or_404(conn, principal, case_id):
        row = conn.execute("SELECT * FROM repro_cases WHERE id=? AND workspace_id=?", (case_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Reproduction case not found")
        return row

    @app.post("/v1/repro-cases/{case_id}/versions", response_model=schemas.ReproCaseView, status_code=201, tags=["reproduction"])
    def new_repro_case_version(case_id: str, body: schemas.ReproCaseVersionCreate, principal=Depends(operator), conn=Depends(get_conn)):
        parent = case_or_404(conn, principal, case_id)
        try:
            made = repro.create_version(conn, principal.workspace_id, parent, body.tool_responses, body.expected, body.note)
        except repro.ReproError as exc:
            raise repro_error(exc) from None
        with tx(conn):
            audit(conn, principal, "repro_case.new_version", made["id"], detail={"parent": parent["id"], "version": made["version"]})
        return repro.case_view(conn, made, settings)

    @app.get("/v1/repro-cases/{case_id}", response_model=schemas.ReproCaseView, tags=["reproduction"])
    def get_repro_case(case_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        return repro.case_view(conn, case_or_404(conn, principal, case_id), settings)

    @app.post("/v1/repro-cases/{case_id}/runs", response_model=schemas.JobAccepted, status_code=202, tags=["reproduction"])
    def run_repro_case(case_id: str, principal=Depends(operator), key=Depends(idem), conn=Depends(get_conn)):
        case = case_or_404(conn, principal, case_id)
        view = repro.case_view(conn, case, settings)
        if "harness" in view["missing_prerequisites"]:
            raise ApiError("harness_required", 409, "Attach a registered harness to this case first")
        if "recorded_tool_responses" in view["missing_prerequisites"]:
            raise ApiError("recorded_responses_required", 409, "The failing execution reported no tool responses to substitute")
        if "isolated_runner" in view["missing_prerequisites"]:
            raise ApiError("runner_unavailable", 409, view["runner_reason"] or "The isolated runner is not available")
        try:
            job, created = submit_job(conn, principal, "reproduction", {"case_id": case["id"]}, key, settings.max_attempts)
        except jobs.IdempotencyConflict:
            raise ApiError("idempotency_conflict", 409, "Idempotency-Key was already used for a different request") from None
        if created:
            with tx(conn):
                audit(conn, principal, "repro_case.run", job["id"], detail={"case": case["id"]})
        return _accepted(job, created)

    @app.get("/v1/repro-runs/{run_id}", response_model=schemas.ReproRunView, tags=["reproduction"])
    def get_repro_run(run_id: str, principal=Depends(reader), conn=Depends(get_conn)):
        row = conn.execute("SELECT * FROM repro_runs WHERE id=? AND workspace_id=?", (run_id, principal.workspace_id)).fetchone()
        if row is None:
            raise ApiError("not_found", 404, "Reproduction run not found")
        return repro.run_view(row)

    # ------------------------------------------------------------ audit
    @app.get("/v1/audit", response_model=schemas.AuditList, tags=["meta"])
    def audit_log(limit: int = Query(100, ge=1, le=500), principal=Depends(operator), conn=Depends(get_conn)):
        rows = conn.execute("SELECT id,ts,key_id,action,subject,outcome,detail_json FROM audit_log "
                            "WHERE workspace_id=? ORDER BY id DESC LIMIT ?", (principal.workspace_id, limit)).fetchall()
        return {"items": [{"id": r["id"], "ts": r["ts"], "key_id": r["key_id"], "action": r["action"],
                           "subject": r["subject"], "outcome": r["outcome"], "detail": json.loads(r["detail_json"])}
                          for r in rows]}

    return app


def app_factory():  # for ``uvicorn agentfabric.studio.api:app_factory --factory``
    return create_app()
