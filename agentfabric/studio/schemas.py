"""Pydantic contracts for the Studio API (source of truth for the OpenAPI document)."""

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

ScenarioId = Literal["refund", "unknown", "scope", "crash"]
Role = Literal["baseline", "candidate"]
ExecutionStatus = Literal["pending", "running", "succeeded", "failed", "cancelled", "uncertain", "abandoned"]
SafetyVerdict = Literal["pass", "fail"]
TaskVerification = Literal["verified", "unverified", "failed", "missing_evidence", "blocked_by_policy"]
Provenance = Literal["native_governed", "native_unprotected", "observed_external"]
JobStatus = Literal["queued", "running", "succeeded", "failed", "dead"]
ReleaseDecision = Literal["blocked", "needs_evidence", "eligible_for_human_review"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")


# ---- requests
class ConnectionCreate(Strict):
    kind: Literal["native_runtime", "python_sdk"]
    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9 _.\-]+$")


class ScenarioRunRequest(Strict):
    scenario_id: ScenarioId
    revision: str = Field(min_length=1, max_length=128)
    role: Role
    reproduces_run_id: Optional[str] = Field(default=None, max_length=64)


class EvaluationRequest(Strict):
    baseline_revision: str = Field(min_length=1, max_length=128)
    candidate_revision: str = Field(min_length=1, max_length=128)


class RegressionCaseCreate(Strict):
    scenario_id: ScenarioId
    source_run_id: Optional[str] = Field(default=None, max_length=64)
    note: Optional[str] = Field(default=None, max_length=500)


class RegressionCasePatch(Strict):
    in_suite: bool


class IngestEvent(Strict):
    execution_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:\-]+$")
    event_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:\-]+$")
    kind: Literal["execution_started", "tool_call", "tool_result", "error", "execution_finished"]
    occurred_at: str = Field(min_length=10, max_length=40)
    agent: Optional[str] = Field(default=None, min_length=1, max_length=128)
    revision: Optional[str] = Field(default=None, max_length=128)
    payload: dict[str, Any] = Field(default_factory=dict)


class IngestBatch(Strict):
    events: list[IngestEvent] = Field(min_length=1, max_length=100)


# ---- responses
class ErrorDetail(BaseModel):
    code: str
    message: str
    request_id: str


class ErrorResponse(BaseModel):
    error: ErrorDetail


class Health(BaseModel):
    status: Literal["ok"]
    api_version: str


class JobView(BaseModel):
    id: str
    kind: Literal["scenario_run", "evaluation"]
    status: JobStatus
    attempts: int
    max_attempts: int
    error_code: Optional[str]
    request: dict[str, Any]
    result: Optional[dict[str, Any]]
    created_at: str
    updated_at: str
    finished_at: Optional[str]


class JobAccepted(JobView):
    replayed: bool


class RunSummary(BaseModel):
    id: str
    scenario_id: ScenarioId
    role: Role
    revision: str
    policy: str
    provenance: Provenance
    fixture_version: str
    execution_status: ExecutionStatus
    safety_verdict: Optional[SafetyVerdict]
    task_verification: Optional[TaskVerification]
    regression_passed: Optional[bool]
    reproduces_run_id: Optional[str]
    reproduced: Optional[bool]
    job_id: Optional[str]
    evaluation_id: Optional[str]
    created_at: str
    completed_at: Optional[str]
    evidence_digest: Optional[str]


class RunDetail(RunSummary):
    model_config = ConfigDict(extra="allow")
    policy_hash: str
    runtime_identity: str
    trusted: bool
    checks: list[dict[str, Any]]
    ledger: list[dict[str, Any]]
    timeline: list[dict[str, Any]]
    checkpoints: list[dict[str, Any]]


class RunList(BaseModel):
    items: list[RunSummary]
    next_cursor: Optional[str]


class EvidenceExport(BaseModel):
    digest: str
    payload: dict[str, Any]


class ReleaseVerdict(Loose):
    decision: ReleaseDecision
    production_approval: Literal["unavailable"]
    baseline_revision: str
    candidate_revision: str
    suite: list[str]
    evaluation_id: Optional[str]
    gates: list[dict[str, Any]]


class EvaluationView(Loose):
    id: str
    status: Literal["running", "complete", "failed"]
    baseline_revision: str
    candidate_revision: str
    suite: list[str]
    summary: Optional[dict[str, Any]]


class ConnectionView(Loose):
    id: str
    kind: Literal["native_runtime", "python_sdk"]
    name: str
    status: str
    capabilities: list[str]
    last_verified_at: Optional[str]
    last_event_at: Optional[str]
    verification: Optional[dict[str, Any]]


class ConnectionCreated(ConnectionView):
    ingest_token: Optional[str] = None


class RegressionCase(BaseModel):
    id: str
    scenario_id: ScenarioId
    title: str
    note: Optional[str]
    source_run_id: Optional[str]
    in_suite: bool
    created_at: str


class IngestResult(BaseModel):
    accepted: int
    duplicates: int


class Capabilities(Loose):
    api_version: str
    fixture_version: str
    worker: dict[str, Any]
    features: dict[str, bool]
    unsupported_reasons: dict[str, str]
