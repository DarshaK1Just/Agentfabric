# Codex integration handoff — backend `dev/phase-h-final`

Base: PR #11 `737054cd8b8b9d28a76acb750b6bc5abfec9036b`. This branch adds the authoritative external-runner protocol. Python is the
ONLY state machine; a runner is a client. **Never retry ambiguous Go work in Python, and never fall back to Python after an uncertain
Go dispatch** — resolve it (below) or leave it unresolved.

## Configuration (all disabled/denied by default)
| Variable | Needed for |
|---|---|
| `AGENTFABRIC_EXECUTION_SECRET` (>= 32 chars) | the whole protocol. Unset => every `/v1/executions/*`, `/v1/dispatch/begin|complete`, `/v1/artifacts/intents*` call answers `503 execution_authority_unconfigured`. The runner must NOT hold it. |
| `AGENTFABRIC_MAX_ARTIFACT_BYTES` (default 64 MiB) | upload limit for `PUT .../content` |
| `AGENTFABRIC_ARTIFACT_STORE` | `file:///dir` or `s3://bucket/prefix` (see `docs/storage.md`) |
| `AGENTFABRIC_DISPATCH_QUIESCENCE_SECONDS` (default 300) | window before a not-applied decision is even considered |
| `AGENTFABRIC_LEDGERS=name=path@workspace` | a ledger is readable only by the named workspaces |
| keys: `issue-key --permission reconcile|accept_risk|approve|secrets` | restricted permissions; granted only by the host CLI |

## The protocol (every call: `Authorization: Bearer <operator key>` + `X-Execution-Token`)
`token = HMAC-SHA256(secret, "agentfabric.exec/1|<workspace>|<job>|<worker>|<epoch>")` — derived by the Python worker that owns the claim
(`agentfabric.studio.executions.token_for`) and handed to the runner for that claim only.

1. `POST /v1/executions/admit {job_id, worker_id, lease_epoch, incarnation, deadline_seconds?}` pins ONE runner incarnation per claim and
   an immutable deadline. Another incarnation => `409 incarnation_conflict`.
2. `GET /v1/executions/{job}/state?worker_id=&lease_epoch=` => `proceed:false` when cancelled or past the deadline. Stop then.
3. `POST /v1/dispatch/begin {..., incarnation}` BEFORE any external effect (single-use authorization requested for this job AND provider).
   `decision: dispatch` | `replay`; refusals: `lease_lost`, `job_cancelled`, `deadline_exceeded`, `unresolved_effect`, `authorization_*`,
   `not_admitted`, `incarnation_mismatch`.
4. Call the provider with `intent.idempotency_key`.
5. `POST /v1/dispatch/{id}/complete {job_id, worker_id, lease_epoch, incarnation, attempt_id, outcome, receipt}` — `attempt_id` and
   `incarnation` are mandatory (422 without). Accepted after the lease is lost (flagged `stale_completion`): authenticity is still proven.
   Use `uncertain` for timeouts/lost responses; `failed` only for a definite refusal.
6. `POST /v1/executions/facts` immutable observations (exit, resource, attestation, progress, log_summary). They never change job state.
7. Artifacts: `POST /v1/artifacts/intents {…, kind, sha256, size, manifest}` -> `PUT /v1/artifacts/intents/{id}/content?job_id=&worker_id=&lease_epoch=&incarnation=`
   (octet-stream) -> `POST /v1/artifacts/intents/{id}/register`. Bundle format = `agentfabric.studio.artifacts.pack` (tar: `MANIFEST.json` +
   `files/<path>`, deterministic). Registration re-reads the STORED bytes, re-hashes, checks size and manifest, extracts safely, then
   registers in one transaction fenced by the claim. Duplicates are idempotent; missing bytes => `409 artifact_missing` (retry);
   corrupt bytes => `422 artifact_corrupt` + intent rejected + object removed; lost claim => `409 lease_lost`.

## Reopening an unresolved effect (what is and is not allowed)
Lease expiry, a missing receipt and elapsed time NEVER authorise a redispatch. `POST /v1/dispatch/{id}/resolve`:
`applied` (needs reconcile) when the provider shows it or an operator attests; `not_applied` additionally needs (a) the dispatcher dead,
(b) the quiescence window, (c) the provider NOT showing the effect, and (d) EITHER conclusive provider proof the key can no longer
commit (adapter method `proves_non_application(key)`, e.g. a tombstone its own write path honours) OR a `risk_acceptance
{statement>=20 chars, accepts:"duplicate_effect_possible"}` from a key holding `accept_risk`. Otherwise `409 risk_decision_required`.

## Run it
```bash
python -m examples.runner_protocol_demo --url http://127.0.0.1:8787 --operator-key "$KEY" --execution-secret "$SECRET" \
  --workspace "$WS" --job "$JOB" --worker "$WORKER" --epoch "$EPOCH" --authorization "$ACT" --ledger /tmp/provider.db
```
(`studio_tests/test_handoff_example.py` runs exactly this against a separately started server.)

## Verify
```bash
AGENTFABRIC_REQUIRE_FULL=1 python -m unittest studio_tests.test_runner_protocol studio_tests.test_handoff_example \
    studio_tests.test_dispatch studio_tests.test_hypotheses studio_tests.test_assurance_corrections studio_tests.test_telemetry_integrity -v
AGENTFABRIC_REQUIRE_FULL=1 AGENTFABRIC_TEST_DATABASE_URL=postgresql://... AGENTFABRIC_STUDIO_TEST_BACKEND=postgres \
    python -m unittest discover -s studio_tests -t .          # whole suite on PostgreSQL
python -m agentfabric.studio openapi --output /tmp/o.json && diff docs/openapi.json /tmp/o.json   # contract is current
```

## Migration / rollback
Migration 15 is ADDITIVE (4 tables, 1 column); applied automatically by `serve`/`worker`/`doctor`. There is no down-migration, and an
older build refuses a newer schema ("database is newer"). Rollback = stop writers, `python -m agentfabric.studio backup` BEFORE
upgrading, and restore that backup with the older build; or keep the new build and leave the protocol disabled (unset the secret).

## Unresolved / not claimed
* AF-A01..A06: the independent acceptance kit (`afaccept`) was NOT available, so the original reproducers were NOT run: **BLOCKED**.
* Real Stripe, GitHub Actions, AWS S3: not exercised. Financial/amount quotas: not implemented.
* Fencing never retracts a dispatched effect; a delayed request beyond the quiescence window is a documented, risk-accepted gap.
* Cross-host resume of an unsealed in-flight scenario run still refuses (`RunStateUnavailable`).
* Lease/ownership of Go's *own* state, performance, and independent acceptance are Codex's.
