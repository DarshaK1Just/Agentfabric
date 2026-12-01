# Runtime governance and recovery (Phase F)

What is guaranteed, what is only validated, and what is out of scope. Test names refer to this repository.

**Two limits that shape every claim here.**
1. Nothing promises exactly-once effects across arbitrary providers. If an action may already have happened, the runtime
   does not redispatch unless provider semantics and verified evidence say a retry is safe.
2. Passive observation cannot prevent an external action. Enforcement is claimed only for calls routed through a control
   boundary: the native runtime's dispatch, or the action-request API below, which an agent must call and honour.

## Requirement map

| Requirement | Status | Where / evidence |
|---|---|---|
| Durable effect intent before dispatch | existing, validated | `EffectIntent` is journaled before the adapter runs (`agentfabric/state.py`, `runtime.py`); `tests/test_crashes.py`, `tests/test_governed.py`; Studio: `test_worker_killed_after_provider_commit_before_runtime_completion` |
| Stable logical-operation identity | existing, validated | `effect_key` = digest of namespace, run, definition and step; independent of attempt number |
| Provider-supported idempotency | existing, provider-dependent | the key is passed to the provider; whether it deduplicates is the provider's property (scenario `unknown` models one that does not) |
| Receipt verification and reconciliation | existing, validated | scenarios reconcile only from independent provider ledgers (`studio/scenarios.py::_reconcile`); verifiers read the ledgers directly |
| Fencing against stale workers | existing, validated | lease epochs; `test_stale_worker_cannot_complete_a_reassigned_job` |
| Bounded retries | existing, validated | `test_retries_are_bounded_and_end_dead`, `test_logic_errors_fail_immediately_without_retry` |
| Safe lease expiry and reassignment | existing, validated | `studio/jobs.py::expire_leases`; restart test `test_state_survives_api_and_worker_restarts` |
| Explicit uncertain states | existing, validated | `EffectUncertain`; scenario `unknown` ends `uncertain`; a second `run()` performs no adapter call |
| **Cancellation** | **new** | `POST /v1/jobs/{id}/cancel`. A queued job never starts. A running job stops at its next safe boundary (before the next run of an evaluation). A single scenario run that has started cannot be interrupted and effects already dispatched are never rolled back; the response says so. `CancellationTests` |
| **Backpressure** | **new** | `AGENTFABRIC_MAX_ACTIVE_JOBS` (default 500) per workspace; new work gets `429 queue_full`, idempotent replays are still answered. `BackpressureTests`. The sandbox already has a host-wide concurrency cap |
| **Audited manual reconciliation** | **new** | `POST /v1/runs/{id}/reconcile`. Needs a key with the `reconcile` permission, named evidence `{source, reference}`, and is **cross-checked against the provider's own ledger**: attesting an outcome the ledger contradicts is refused. It is an overlay (`provenance: operator_attested`); the sealed journal and evidence are never altered. `ReconciliationTests` |
| **Restricted permissions** | **new** | `reconcile` and `approve` live on operator keys and are granted only by `python -m agentfabric.studio issue-key --permission ...` on the host. There is deliberately no HTTP endpoint for it. `PermissionTests` |
| **Capability-scoped authorization** | existing + new | native runtime: principal, tool and version grants (`capabilities.py`). Control boundary: declarative, deny-by-default, first-match action policies (`/v1/action-policies`) |
| **Action-specific approvals** | **new** | `/v1/action-requests`: allowed, denied or pending. A person with `approve`, who is not the requester, decides. An authorization is redeemed once, for exactly the approved arguments, and expires. `ActionApprovalTests` |
| **Environment isolation and destructive-action safeguards** | **new** | a policy governs only the environments it lists; every request names one; a rule marked destructive can never simply `allow` (rejected at registration); undecidable conditions never allow |
| Independent verification of authorization | **new** | contract assertion `authorized` with `source: control_plane` passes only when each call matches an authorization redeemed for those exact arguments; a call made without asking has none and fails |

## Using the control boundary

```
POST /v1/action-requests   (Idempotency-Key required)   {policy_id, tool, environment, args, execution_ref?}
  -> status allowed | denied | pending
GET  /v1/action-requests/{id}                            agent polls while pending
POST /v1/action-requests/{id}/decision                   approver: {decision: approve|reject, note}
POST /v1/action-requests/{id}/consume   {args}           agent redeems once, then performs the action
```
Arguments are stored redacted for approvers and audited by digest only; the digest is computed over the original
arguments, so a changed argument cannot ride on an earlier approval.

## Not covered
* A wrapper that makes an agent's tool *refuse* to run without a redeemed authorization. The API provides the decision;
  a framework adapter still has to enforce it (LangChain callbacks cannot veto a call).
* Reconciliation for externally observed executions (no journal to reconcile) and for real providers (the ledger
  cross-check exists only for native scenarios' providers).
* Cancelling a scenario run mid-effect, and any automatic rollback of external effects.
* Studio screens for approvals, reconciliation and cancellation (API only).
