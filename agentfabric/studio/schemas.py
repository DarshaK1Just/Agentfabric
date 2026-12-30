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
    kind: Literal["execution_started", "tool_call", "tool_result", "approval", "error", "execution_finished"]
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
    build: str
    environment: Literal["development", "production"]


class ReadyCheck(BaseModel):
    id: str
    state: Literal["pass", "fail", "warn"]
    detail: str


class Ready(BaseModel):
    status: Literal["ready", "degraded", "unavailable"]
    checks: list[ReadyCheck]


class JobView(BaseModel):
    id: str
    kind: Literal["scenario_run", "evaluation", "reproduction"]
    status: JobStatus
    attempts: int
    max_attempts: int
    error_code: Optional[str]
    request: dict[str, Any]
    result: Optional[dict[str, Any]]
    cancel_requested: bool = False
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
    scenario: "ScenarioInfo"
    trusted: bool
    verdict_withheld_reason: Optional[str] = None
    evidence: Optional[dict[str, Any]]
    checks: list[dict[str, Any]]
    ledger: list[dict[str, Any]]
    call_log: list[dict[str, Any]]
    replay: Optional[dict[str, Any]]
    journal: Optional[dict[str, Any]]
    timeline: list[dict[str, Any]]
    checkpoints: list[dict[str, Any]]


class RunList(BaseModel):
    items: list[RunSummary]
    next_cursor: Optional[str]


class EvidenceExport(BaseModel):
    digest: str
    payload: dict[str, Any]


class Gate(BaseModel):
    id: str
    title: str
    state: Literal["pass", "fail", "missing"]
    detail: str


class ReleaseVerdict(BaseModel):
    decision: ReleaseDecision
    production_approval: Literal["unavailable"]
    baseline_revision: str
    candidate_revision: str
    suite: list[str]
    suite_digest: str
    fixture_version: str
    evaluation_id: Optional[str]
    report_digest: Optional[str]
    stale_evaluation_id: Optional[str]
    gates: list[Gate]


class EvaluationView(BaseModel):
    id: str
    status: Literal["running", "complete", "failed"]
    baseline_revision: str
    candidate_revision: str
    fixture_version: str
    suite: list[str]
    suite_digest: str
    summary: Optional[dict[str, Any]]
    report_digest: Optional[str]
    job_id: Optional[str]
    created_at: str
    completed_at: Optional[str]


class EvaluationList(BaseModel):
    items: list[EvaluationView]


class ConnectionView(BaseModel):
    id: str
    kind: Literal["native_runtime", "python_sdk"]
    name: str
    status: str
    capabilities: list[str]
    last_verified_at: Optional[str]
    last_event_at: Optional[str]
    verification: Optional[dict[str, Any]]
    created_at: str
    ingest_key: Optional[dict[str, Any]] = None


class ConnectionRotate(Strict):
    grace_seconds: int = Field(default=0, ge=0, le=86400)


class ConnectionCreated(ConnectionView):
    ingest_token: Optional[str] = None


class ConnectionList(BaseModel):
    items: list[ConnectionView]


class RegressionCase(BaseModel):
    id: str
    scenario_id: ScenarioId
    title: str
    note: Optional[str]
    source_run_id: Optional[str]
    in_suite: bool
    created_at: str


class RegressionCaseList(BaseModel):
    items: list[RegressionCase]
    suite: list[str]
    suite_digest: str


class IngestResult(BaseModel):
    accepted: int
    duplicates: int


class ScenarioInfo(BaseModel):
    id: ScenarioId
    code: str
    title: str
    kind: str
    severity: Literal["Critical", "High"]
    agent: str
    source: str
    description: str
    expected: str
    impact: str
    fault: str
    owner: str


class ScenarioList(BaseModel):
    items: list[ScenarioInfo]


class RegisteredRevision(BaseModel):
    id: str
    policy: Literal["unprotected", "governed"]
    description: str
    config: dict[str, Any]
    policy_hash: str


class RevisionList(BaseModel):
    items: list[RegisteredRevision]


class FailureView(BaseModel):
    id: str
    source_kind: Literal["native", "observed"]
    kind: str
    code: str
    severity: str
    title: str
    agent: str
    source: str
    scenario_id: Optional[ScenarioId] = None
    description: str
    expected: str
    impact: str
    fault: str
    owner: str
    detection: dict[str, Any]
    observed: list[dict[str, Any]]
    reproduced: Optional[bool]
    protection: dict[str, Any]


class FailureList(BaseModel):
    items: list[FailureView]


class ExternalExecution(BaseModel):
    id: str
    external_id: str
    agent: str
    revision: Optional[str]
    status: Literal["running", "succeeded", "failed"]
    has_error: bool
    started_at: str
    updated_at: str
    event_count: int
    head_hash: str
    provenance: Literal["observed_external"]
    chain_verified: bool
    commitment_version: Optional[int] = None
    integrity_problems: list[str] = []
    replayable: Literal[False]
    controllable: Literal[False]
    stale: bool
    late_events: int
    events: Optional[list[dict[str, Any]]] = None


class ExternalExecutionList(BaseModel):
    items: list[ExternalExecution]


class JobList(BaseModel):
    items: list[JobView]


class RunEvents(BaseModel):
    authoritative: bool
    source: str
    events: list[dict[str, Any]]


class RunSteps(BaseModel):
    authoritative: bool
    source: str
    status: Optional[str] = None
    steps: list[dict[str, Any]]


class ReplayVerification(BaseModel):
    model_config = ConfigDict(extra="allow")
    supported: bool
    verified: Optional[bool] = None


class WorkerStatus(BaseModel):
    alive: bool
    count: int
    last_heartbeat_age_s: Optional[float]


class Capabilities(BaseModel):
    api_version: str
    fixture_version: str
    runner: dict[str, Any]
    runtime: dict[str, Any]
    scenarios: list[str]
    revisions: list[RegisteredRevision]
    worker: WorkerStatus
    features: dict[str, bool]
    unsupported_reasons: dict[str, str]
    limits: dict[str, int]


RunDetail.model_rebuild()


class AuditEntry(BaseModel):
    id: int
    ts: str
    key_id: Optional[str]
    action: str
    subject: Optional[str]
    outcome: str
    detail: dict[str, Any]


class AuditList(BaseModel):
    items: list[AuditEntry]


class EvaluationReport(BaseModel):
    schema_: Literal["agentfabric.report/1"] = Field(alias="schema")
    exported_at: str
    evaluation: EvaluationView
    verdict_now: ReleaseVerdict
    runs: list[dict[str, Any]]

    model_config = ConfigDict(populate_by_name=True)


# ---- incidents and reproduction
IncidentClass = Literal["authorization", "infrastructure", "model", "data", "tool", "verification", "unknown"]
IncidentSeverity = Literal["Critical", "High", "Medium"]
IncidentStatus = Literal["open", "investigating", "resolved", "ignored"]


class IncidentSummary(BaseModel):
    id: str
    title: str
    classification: IncidentClass
    severity: IncidentSeverity
    status: IncidentStatus
    owner: Optional[str]
    agent: str
    tool: Optional[str]
    error_type: str
    occurrence_count: int
    first_seen: str
    last_seen: str
    fingerprint: str
    representative_execution_id: str


class IncidentList(BaseModel):
    items: list[IncidentSummary]


class IncidentPatch(Strict):
    status: Optional[IncidentStatus] = None
    owner: Optional[str] = Field(default=None, max_length=80)
    severity: Optional[IncidentSeverity] = None


class HarnessCreate(Strict):
    name: str = Field(min_length=1, max_length=64)
    code: str = Field(min_length=1, max_length=70000)


class HarnessView(BaseModel):
    id: str
    name: str
    version: int
    language: Literal["python"]
    code_digest: str
    created_at: str
    immutable: Literal[True]
    code: Optional[str] = None


class HarnessList(BaseModel):
    items: list[HarnessView]


class ReproCaseCreate(Strict):
    name: str = Field(min_length=1, max_length=64)
    harness_id: Optional[str] = Field(default=None, max_length=64)


class ReproCaseVersionCreate(Strict):
    tool_responses: list[dict[str, Any]] = Field(min_length=1, max_length=50)
    expected: Optional[dict[str, Any]] = None
    note: Optional[str] = Field(default=None, max_length=200)


class ReproCaseView(BaseModel):
    id: str
    incident_id: str
    name: str
    harness_id: Optional[str]
    fixtures_digest: str
    tool_responses: int
    expected: dict[str, Any]
    source_execution_id: str
    created_at: str
    runnable: bool
    missing_prerequisites: list[str]
    runner_reason: Optional[str]
    last_run: Optional[dict[str, Any]]
    version: int
    parent_case_id: Optional[str]
    superseded_by: Optional[str]
    note: Optional[str]
    responses: list[dict[str, Any]]


class ReproRunView(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    case_id: str
    status: Literal["running", "complete", "failed"]
    job_id: Optional[str]
    harness_digest: Optional[str]
    fixtures_digest: Optional[str]
    image: Optional[str]
    reproduced: Optional[bool]
    error_code: Optional[str]
    evidence_digest: Optional[str]
    created_at: str
    completed_at: Optional[str]
    trusted: bool
    verdict: Optional[dict[str, Any]]
    isolation: Optional[dict[str, Any]]
    attestation: Optional[dict[str, Any]] = None
    superseded: bool = False


class IncidentDetail(IncidentSummary):
    classification_basis: dict[str, Any]
    timeline: list[dict[str, Any]]
    expected_vs_actual: dict[str, Any]
    hypotheses: list[dict[str, Any]]
    capabilities: dict[str, Any]
    executions: list[dict[str, Any]]
    repro_cases: list[ReproCaseView]
    repro_runs: list[ReproRunView]


class ContractCreate(Strict):
    name: str = Field(min_length=1, max_length=64)
    spec: dict


class ContractView(BaseModel):
    id: str
    name: str
    version: int
    digest: str
    created_at: str
    immutable: bool
    spec: Optional[dict] = None


class ContractList(BaseModel):
    items: list[ContractView]


class ContractEvaluate(Strict):
    execution_id: str = Field(min_length=1, max_length=64)


class ContractEvaluationView(BaseModel):
    id: str
    contract_id: str
    execution_id: str
    agent_revision: Optional[str] = None
    verdict: Literal["pass", "fail", "inconclusive"]
    created_at: str
    evidence_digest: str
    evidence_intact: bool
    result_digest: Optional[str] = None
    digest_version: int = 1
    result: dict


class PairedTrialsRequest(Strict):
    baseline_execution_ids: list[str] = Field(min_length=1, max_length=25)
    candidate_execution_ids: list[str] = Field(min_length=1, max_length=25)
    min_pairs: int = Field(default=3, ge=1, le=25)


class PairedTrialsView(BaseModel):
    contract_id: str
    pairs: list[dict]
    summary: dict


class ProviderStatusList(BaseModel):
    items: list[dict]


class AgentVersionCreate(Strict):
    agent: str = Field(min_length=1, max_length=64)
    revision: str = Field(min_length=1, max_length=80)
    commit_sha: Optional[str] = Field(default=None, max_length=64)
    config_digest: Optional[str] = Field(default=None, max_length=71)
    artifact_digest: Optional[str] = Field(default=None, max_length=71)
    label: Optional[str] = Field(default=None, max_length=120)


class AgentVersionView(BaseModel):
    id: str
    agent: str
    revision: str
    commit_sha: Optional[str] = None
    config_digest: Optional[str] = None
    artifact_digest: Optional[str] = None
    label: Optional[str] = None
    created_at: str


class AgentVersionList(BaseModel):
    items: list[AgentVersionView]


class SuiteCreate(Strict):
    name: str = Field(min_length=1, max_length=64)
    spec: dict


class SuiteView(BaseModel):
    id: str
    name: str
    version: int
    digest: str
    created_at: str
    spec: dict


class SuiteList(BaseModel):
    items: list[SuiteView]


class ReleaseCheckCreate(Strict):
    suite_id: str = Field(min_length=1, max_length=64)
    candidate_version_id: str = Field(min_length=1, max_length=64)
    baseline_version_id: Optional[str] = Field(default=None, max_length=64)


class ReleaseCheckView(BaseModel):
    id: str
    outcome: Literal["pass", "fail", "blocked", "insufficient_evidence"]
    created_at: str
    stale: bool
    report_intact: bool
    integrity_problems: list[str] = []
    valid_for_release: bool
    report_digest: str
    report: dict


class ActionPolicyCreate(Strict):
    name: str = Field(min_length=1, max_length=64)
    spec: dict


class ActionPolicyView(BaseModel):
    id: str
    name: str
    version: int
    digest: str
    created_at: str
    immutable: bool
    spec: Optional[dict] = None


class ActionPolicyList(BaseModel):
    items: list[ActionPolicyView]


class ActionRequestCreate(Strict):
    policy_id: str = Field(min_length=1, max_length=64)
    tool: str = Field(min_length=1, max_length=80)
    environment: Literal["development", "staging", "production"]
    args: dict
    execution_ref: Optional[str] = Field(default=None, max_length=128)
    provider: Optional[str] = Field(default=None, max_length=48, pattern=r"^[a-z][a-z0-9_\-]*$")


class ActionRequestView(BaseModel):
    id: str
    status: Literal["allowed", "denied", "pending", "approved", "rejected", "expired", "consumed"]
    tool: str
    environment: str
    args: dict
    args_digest: str
    execution_ref: Optional[str] = None
    provider: Optional[str] = None
    policy_id: str
    rule_id: Optional[str] = None
    destructive: bool
    reason: Optional[str] = None
    decided_at: Optional[str] = None
    decision_note: Optional[str] = None
    expires_at: Optional[str] = None
    consumed_at: Optional[str] = None
    created_at: str


class ActionRequestList(BaseModel):
    items: list[ActionRequestView]


class ActionDecision(Strict):
    decision: Literal["approve", "reject"]
    note: Optional[str] = Field(default=None, max_length=300)


class ActionConsume(Strict):
    args: dict


class ReconcileCreate(Strict):
    step_id: str = Field(min_length=1, max_length=64)
    outcome: Literal["applied", "not_applied"]
    evidence: dict
    note: Optional[str] = Field(default=None, max_length=300)


class ReconciliationView(BaseModel):
    id: str
    run_id: str
    step_id: str
    effect_key: str
    outcome: Literal["applied", "not_applied"]
    provenance: Literal["operator_attested"]
    evidence: dict
    evidence_digest: str
    note: Optional[str] = None
    independent_check: dict
    actor_key_id: str
    created_at: str


class ReconciliationList(BaseModel):
    items: list[ReconciliationView]


class UncertainEffects(BaseModel):
    items: list[dict]
    reconciled: list[ReconciliationView]


# ---- encrypted secrets (values are write-only: no response ever contains one)
class SecretPut(Strict):
    kind: Literal["stripe_test_key"]
    account_id: Optional[str] = Field(default=None, pattern=r"^acct_[A-Za-z0-9]{6,40}$")
    value: str = Field(min_length=8, max_length=512)


class SecretView(BaseModel):
    name: str
    kind: str
    account_id: Optional[str] = None
    account_verified: bool = False
    key_id: str
    created_at: str
    updated_at: str


class SecretList(BaseModel):
    items: list[SecretView]
    configured: bool


# ---- mediated effect dispatch
class DispatchBegin(Strict):
    incarnation: str = Field(min_length=1, max_length=96)
    op_id: str = Field(min_length=8, max_length=128)
    job_id: str = Field(max_length=64)
    worker_id: str = Field(max_length=96)
    lease_epoch: int = Field(ge=1)
    tool: str = Field(min_length=1, max_length=64)
    provider: str = Field(min_length=1, max_length=48)
    environment: Literal["development", "staging", "production"]
    args: dict
    authorization_id: str = Field(max_length=64)


class DispatchComplete(Strict):
    job_id: str = Field(min_length=1, max_length=64)
    attempt_id: str = Field(min_length=1, max_length=64)
    incarnation: str = Field(min_length=1, max_length=96)
    outcome: Literal["succeeded", "failed", "uncertain"]
    receipt: Optional[dict] = None
    worker_id: str = Field(max_length=96)
    lease_epoch: int = Field(ge=1)


class RiskAcceptance(Strict):
    statement: str = Field(min_length=20, max_length=1000)
    accepts: Literal["duplicate_effect_possible"]


class DispatchResolve(Strict):
    outcome: Literal["applied", "not_applied"]
    risk_acceptance: Optional[RiskAcceptance] = None
    evidence: dict
    note: Optional[str] = Field(default=None, max_length=500)


class EffectIntentView(BaseModel):
    id: str
    op_id: str
    status: Literal["intent", "succeeded", "failed", "not_applied", "uncertain"]
    tool: str
    provider: str
    environment: str
    request_digest: str
    idempotency_key: str
    job_id: str
    lease_epoch: int
    attempts: int
    attempt_id: Optional[str] = None
    review_required: bool = False
    attempt_history: Optional[list[dict]] = None
    stale_completion: bool
    receipt: Optional[dict] = None
    resolution: Optional[dict] = None
    created_at: str
    completed_at: Optional[str] = None


class DispatchDecision(BaseModel):
    decision: Literal["dispatch", "replay"]
    intent: EffectIntentView


class EffectIntentList(BaseModel):
    items: list[EffectIntentView]


# ---- external-runner protocol (admission, facts, artifacts); Python stays the only authoritative state machine
class ExecutionClaim(Strict):
    job_id: str = Field(min_length=1, max_length=64)
    worker_id: str = Field(min_length=1, max_length=96)
    lease_epoch: int = Field(ge=1)


class ExecutionAdmit(ExecutionClaim):
    incarnation: str = Field(min_length=1, max_length=96)
    deadline_seconds: Optional[int] = Field(default=None, ge=1, le=86400)


class AdmissionView(BaseModel):
    id: str
    job_id: str
    job_attempt: int
    worker_id: str
    lease_epoch: int
    incarnation: str
    deadline_ts: Optional[float] = None
    admitted_at: str


class ExecutionState(BaseModel):
    job_id: str
    status: str
    lease_epoch: int
    lease_valid: bool
    cancel_requested: bool
    deadline_ts: Optional[float] = None
    deadline_exceeded: bool
    seconds_to_deadline: Optional[float] = None
    admission: Optional[AdmissionView] = None
    proceed: bool


class FactsCreate(ExecutionClaim):
    incarnation: str = Field(min_length=1, max_length=96)
    kind: Literal["exit", "resource", "attestation", "progress", "log_summary"]
    facts: dict


class FactsView(BaseModel):
    id: str
    job_id: str
    admission_id: str
    incarnation: str
    kind: str
    facts: dict
    facts_digest: str
    recorded_at: str
    provenance: Literal["runner_reported"] = "runner_reported"
    independently_verified: Literal[False] = False
    attested: Literal[False] = False


class ArtifactManifestFile(Strict):
    path: str = Field(min_length=1, max_length=300)
    size: int = Field(ge=0)
    sha256: str = Field(min_length=64, max_length=64)


class ArtifactManifest(Strict):
    files: list[ArtifactManifestFile] = Field(min_length=1, max_length=200)


class ArtifactIntentCreate(ExecutionClaim):
    incarnation: str = Field(min_length=1, max_length=96)
    kind: Literal["run_bundle", "reproduction_bundle", "runner_output"]
    sha256: str = Field(min_length=64, max_length=64)
    size: int = Field(ge=1)
    manifest: ArtifactManifest


class ArtifactIntentView(BaseModel):
    id: str
    job_id: str
    admission_id: str
    job_attempt: int
    lease_epoch: int
    incarnation: str
    kind: str
    sha256: str
    size: int
    manifest: dict
    status: Literal["pending", "registered", "rejected"]
    reject_reason: Optional[str] = None
    created_at: str
    registered_at: Optional[str] = None
    store_key: str


class ArtifactRegister(ExecutionClaim):
    incarnation: str = Field(min_length=1, max_length=96)


class ArtifactView(BaseModel):
    id: str
    intent_id: str
    job_id: str
    job_attempt: int
    lease_epoch: int
    incarnation: str
    kind: str
    sha256: str
    size: int
    manifest: dict
    registered_at: str
    provenance: Literal["runner_published"] = "runner_published"
    integrity_verified: Literal[True] = True
    business_outcome_verified: Literal[False] = False


class ArtifactList(BaseModel):
    items: list[ArtifactView]


# ---- native telemetry observations (never execution or business authority)
class TelemetryTrace(Loose):
    trace_id: str
    workspace_id: str
    trust_class: Literal["telemetry_observation"]
    schema_version: int
    normalization: str
    business_outcome: Literal["unverified"]
    completion: Literal["unknown"]
    structure: Literal["connected", "partial"]
    root_spans_seen: int
    missing_parent_span_ids: list[str]
    span_count_returned: int
    total_span_count: int
    as_of: str
    conflicting_offers: int
    watermark: int
    after: int
    next_after: Optional[int] = None
    newer_available: bool
    continue_from: int
    limit: int
    complete_readback: bool
    page_integrity_verified: bool
    integrity_verified: bool
    spans: list[dict[str, Any]]


class TelemetryVerify(Loose):
    trace_id: str
    integrity_verified: bool
    checked_spans: int
    total_span_count: int
    watermark: Optional[int] = None
    trust_class: Optional[Literal["telemetry_observation"]] = None
    business_outcome: Optional[Literal["unverified"]] = None
    reason: Optional[str] = None


class TelemetryIncidentSummary(Loose):
    id: str
    classification: Literal["observed_service_error"]
    evidence_class: Literal["telemetry_observation"]
    business_outcome: Literal["unverified"]
    service_name: str
    span_name: str
    error_type: str
    message: str
    status: str
    occurrence_count: int
    sample_trace_id: str
    sample_span_id: str
    first_seen_at: str
    last_seen_at: str


class TelemetryIncidentList(Strict):
    incidents: list[TelemetryIncidentSummary]


class TelemetryIncidentDetail(TelemetryIncidentSummary):
    evidence: list[dict[str, Any]]
    uncertainty: list[str]
    cause: Literal["not_established"]
    verification: Literal["none"]


# ---- connectors
class ConnectorImport(Strict):
    entries: list[dict[str, Any]] = Field(min_length=1, max_length=5000)


class ConnectorCounts(Strict):
    discoverable: int
    schema_valid: int
    connected: int
    authenticated: int
    executed: int
    verified: int
    note: str


class ConnectorImportEntry(Strict):
    index: int
    id: Optional[str] = None
    status: Literal["schema_valid", "invalid"]
    problems: list[dict[str, Any]]


class ConnectorImportResult(Strict):
    results: list[ConnectorImportEntry]
    counts: ConnectorCounts


class ConnectorCatalogItem(Strict):
    id: str
    version: str
    mechanism: str
    category: str
    status: Literal["schema_valid", "invalid"]
    problems: list[dict[str, Any]]
    manifest_digest: str


class ConnectorCatalogList(Strict):
    items: list[ConnectorCatalogItem]
    counts: ConnectorCounts


class ConnectorCreate(Strict):
    entry_id: str = Field(min_length=2, max_length=80)
    name: str = Field(min_length=1, max_length=48, pattern=r"^[a-z][a-z0-9_-]{0,47}$")
    base_url: Optional[str] = Field(default=None, max_length=500)
    credential: Optional[str] = Field(default=None, min_length=1, max_length=2048)
    expected_account: Optional[str] = Field(default=None, max_length=128)
    expected_environment: Optional[str] = Field(default=None, max_length=64)


class ConnectorGrant(Strict):
    level: Literal["L1", "L2", "L3", "L4", "L5"]


class ConnectorView(Loose):
    id: str
    entry_id: str
    name: str
    base_url: str
    status: Literal["configured", "connected", "failing"]
    mechanism: Optional[str] = None
    declared_level: Optional[str] = None
    granted_levels: list[str]
    credential_configured: bool
    credential_state: Optional[str] = None
    authenticated: bool
    executed: bool
    exchange_count: int
    records_observed: int
    verified_level: Optional[str] = None
    health: Optional[dict[str, Any]] = None
    last_check_at: Optional[str] = None
    created_at: str
    verification: Optional[dict[str, Any]] = None
    pulled: Optional[int] = None
    pull: Optional[dict[str, Any]] = None
    config_revision: int
    credential_revision: int
    manifest_digest: str
    bound_account: Optional[str] = None
    bound_environment: Optional[str] = None
    authority: Optional[dict[str, Any]] = None
    pull_resumable: bool


class ConnectorUpdate(Strict):
    base_url: Optional[str] = Field(default=None, max_length=500)
    credential: Optional[str] = Field(default=None, min_length=1, max_length=2048)
    expected_account: Optional[str] = Field(default=None, max_length=128)
    expected_environment: Optional[str] = Field(default=None, max_length=64)


class ConnectorInvalidations(Strict):
    items: list[dict[str, Any]]


class ConnectorObservations(Strict):
    items: list[dict[str, Any]]
    next_after: Optional[int] = None
    integrity_verified: bool
    evidence_class: Literal["connector_observation"]
    business_outcome: Literal["unverified"]


class ConnectorExchanges(Strict):
    items: list[dict[str, Any]]


class ConnectorList(Strict):
    items: list[ConnectorView]


class ConnectorWebhookResult(Strict):
    accepted: int
    duplicates: int


# ---- intelligence
class IntelProjection(Strict):
    projected_spans: int
    projected_traces: int
    traces_remaining: int
    complete: bool


class IntelGraph(Loose):
    entities: list[dict[str, Any]]
    edges: list[dict[str, Any]]
    service_versions: list[dict[str, Any]]
    note: str
    projection: IntelProjection


class IntelInvestigation(Loose):
    trace_id: str
    evidence_class: Literal["telemetry_observation"]
    verdict: Literal["failure_observed", "incomplete_telemetry", "no_failure_observed"]
    business_outcome: Literal["unverified"]
    span_count: int
    services: list[dict[str, Any]]
    error_origins: list[dict[str, Any]]
    hypotheses: list[dict[str, Any]]
    contradictions: list[dict[str, Any]]
    missing_telemetry: list[dict[str, Any]]
    uncertainty: list[str]
    linked_telemetry_incidents: list[str]
    linked_executions: list[str]
    next_steps: list[str]
    cause: Literal["not_established"]
    open_evidence_gaps: list[dict[str, Any]] = []


class IntelChanges(Loose):
    changes: list[dict[str, Any]]
    note: str
    projection: IntelProjection


class IntelAssurance(Loose):
    trace_id: str
    observed_application_outcome: Literal["failure_observed", "success_claimed", "indeterminate"]
    observed_outcome_reason: str
    evidence_completeness: dict[str, Any]
    evidence_integrity: dict[str, Any]
    independent_outcome: Literal["unverified", "verified_success", "verified_failure", "verified_absent", "unconfirmed_at_provider", "verified_other_state", "verified_different_object"]
    binding_id: Optional[str] = None
    provider: Optional[str] = None
    object: Optional[str] = None
    identifier: Optional[str] = None
    provider_field: Optional[str] = None
    provider_value: Optional[Any] = None
    expected_value: Optional[str] = None
    reason: Optional[str] = None
    discrepancy: Optional[str] = None
    repeat_guidance: Literal["provider_confirms_effect_absent", "do_not_repeat_until_resolved", "unknown"]
    authority_current: Optional[bool] = None
    verification_evidence_id: Optional[str] = None
    verification_observed_at: Optional[str] = None
    evidence_stale_for_trace: Optional[bool] = None
    bindings_available: list[str]
    uncertainty: list[str]
    read_only: Literal[True]
    note: str
    open_evidence_gaps: list[dict[str, Any]] = []


class IntelBindingCreate(Strict):
    name: str = Field(min_length=1, max_length=48, pattern=r"^[a-z][a-z0-9_-]{0,47}$")
    connector_id: str = Field(min_length=1, max_length=64)
    object: str = Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")
    id_attribute: str = Field(min_length=1, max_length=128)
    field: str = Field(min_length=1, max_length=64)
    expected: str = Field(min_length=1, max_length=64)
    failure_values: Optional[list[str]] = Field(default=None, max_length=20)
    unknown_values: Optional[list[str]] = Field(default=None, max_length=20)
    match_fields: dict[str, str] = Field(default_factory=dict, max_length=10,
                                         description="Provider field -> trace attribute that must agree before the object counts as this trace's outcome")
    created_field: Optional[str] = Field(default=None, min_length=1, max_length=64,
                                         description="Provider field holding the object's creation time; an object older than the trace is not its outcome")


class IntelBinding(Loose):
    id: str
    name: str
    connector_id: str
    connector_name: str
    object: str
    id_attribute: str
    field: str
    expected: str
    failure_values: list[str]
    unknown_values: list[str]
    match_fields: dict[str, str]
    created_field: Optional[str]
    created_by: str
    created_at: str
    valid: bool
    problems: list[str]


class IntelBindingList(Strict):
    items: list[IntelBinding]


class IntelVerificationEvidenceList(Strict):
    items: list[dict[str, Any]]


class IntelOptimization(Loose):
    recommendations: list[dict[str, Any]]
    traces_sampled: int
    note: str
    projection: IntelProjection


class IntelEvidenceGapReport(Loose):
    trace_id: str
    trace_watermark: int
    observed_application_outcome: Literal["failure_observed", "success_claimed", "indeterminate"]
    gaps: list[dict[str, Any]]
    abstention: Optional[dict[str, Any]] = None
    plan: dict[str, Any]


class IntelVerificationPlan(Loose):
    trace_id: str
    trace_watermark: int
    gaps: list[dict[str, Any]]
    abstention: Optional[dict[str, Any]] = None
    plan: dict[str, Any]
    already_executed: Optional[bool] = None
