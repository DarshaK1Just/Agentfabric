# Execution contract (stable interface for runners and gateways)

One authoritative state machine lives in the Python control plane (`jobs.py`, `dispatch.py`). Any other executor (the
future Go runner, an SDK wrapper, a gateway) is a *client* of this contract. It never claims work by itself, never invents
job or effect state, and never bypasses authorization or evidence.

## Ownership
* A job is claimed in the control plane (`jobs.claim`); the claim yields `job_id`, `worker_id` (unique per process) and
  `lease_epoch`. Together they are the **ownership token**.
* Leases are judged by the DATABASE clock. A holder must renew continuously (`LeaseKeeper`: every lease/3, own connection);
  failing to renew for a full lease period means ownership is lost.
* Every transition is a conditional update on `(job_id, worker_id, lease_epoch, running, unexpired)`. A holder that lost
  ownership cannot finish, fail, or renew the job.

## Cancellation
`POST /v1/jobs/{id}/cancel`. A queued job is cancelled at once; a running job gets `cancel_requested_at`. Executors check at
safe boundaries (`jobs.check_cancel`, and `begin` below) and stop. Effects already dispatched are not undone.

## Effect dispatch (`/v1/dispatch/*`) — the only sanctioned way to perform an external effect on behalf of a job
1. `POST /v1/dispatch/begin {op_id, job_id, worker_id, lease_epoch, tool, provider, environment, args, authorization_id}`
   One transaction: re-validate lease and epoch (database clock), refuse if cancelled, redeem the single-use authorization for
   exactly `tool/environment/args` in this workspace, commit the durable **intent** (immutable `request_digest`).
   Responses: `decision: "dispatch"` (call the provider now, with the returned `idempotency_key`), `decision: "replay"`
   (already succeeded: use the recorded receipt, do NOT call), or an error:
   `lease_lost`, `job_cancelled`, `unresolved_effect` (an earlier attempt has an unknown outcome: do NOT dispatch),
   `request_mismatch`, `authorization_*`.
2. Call the provider with `idempotency_key` (stable for the logical operation `op_id`, identical on every attempt).
3. `POST /v1/dispatch/{id}/complete {outcome: succeeded|failed|uncertain, receipt, worker_id, lease_epoch}`.
   Always recorded, flagged `stale_completion` when the lease was lost meanwhile. Use `uncertain` for timeouts and any response
   that may not reflect the provider's state; use `failed` only when the provider positively refused.
4. Unresolved effects (`intent`/`uncertain`) are resolved only by `POST /v1/dispatch/{id}/resolve` (needs the `reconcile`
   permission), cross-checked with the provider's own record when it can be queried, attributed and audited. Never by timeout.

`op_id` is chosen by the caller and must be stable across retries and process restarts (e.g. derived from the step identity).

## What is and is not guaranteed
* Guaranteed: no automatic redispatch of a logical operation whose outcome is unknown; one authorization buys one intent;
  the intent is durable before any provider call; ownership is checked when `begin` commits.
* Not guaranteed (and never claimed): retraction of an effect after ownership is lost; exactly-once at providers that ignore
  idempotency keys; detection of a provider-side effect that no one reports (it stays `intent` until resolved).
* `World.log_call` fencing in `scenarios.py` is specific to the synthetic native scenarios. It is NOT a general customer
  tool boundary; this contract is.

## Results and artifacts
A completed run is sealed into an immutable, content-addressed bundle (`docs/storage.md`); results are read through the run
and evidence APIs, never from a host path. Evidence integrity is recomputed on read.

## Versioning
The OpenAPI document (`docs/openapi.json`) is the wire contract; changes to the dispatch endpoints are additive or bump `/v1`.
