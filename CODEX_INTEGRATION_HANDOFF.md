# Codex integration handoff — backend baseline PR #13 `4f5f962` (tag `backend-baseline-pr13`)

**Status: FROZEN integration baseline. Not an independently accepted production release.** Resume backend work only for a confirmed integration defect or an independent QA finding. Evidence: `evidence-pr13/` (outside the repo, with SHA256SUMS). Codex 1 owns product integration, Go interoperability and Studio; Codex 2 owns independent acceptance.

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
AGENTFABRIC_REQUIRE_FULL=1 python -m unittest studio_tests.test_review_corrections -v     # the five review hypotheses
```

## Migration / rollback
Migration 15 is ADDITIVE (4 tables, 1 column); applied automatically by `serve`/`worker`/`doctor`. There is no down-migration, and an
older build refuses a newer schema ("database is newer"). Rollback = stop writers, `python -m agentfabric.studio backup` BEFORE
upgrading, and restore that backup with the older build; or keep the new build and leave the protocol disabled (unset the secret).

## Contract changes in the review correction (read these first)
| Area | Change |
|---|---|
| Completion | `dispatch.complete` is bound to the attempt's OWN job: the authenticated `job_id` must equal the job that began the attempt, else `403 not_the_dispatcher` (previously a token for another job with the same worker id, epoch and incarnation could complete it). Python signature gains required `job_id`. |
| Artifacts | A wrong manifest on valid bytes is `422 manifest_mismatch` and NEVER deletes the object (content-addressed objects are shared). Corrupt bytes are deleted only if no registered artifact or other live intent references them, under the same lock registration takes. Announcing, uploading or registering after the job deadline is `409 deadline_exceeded`. |
| Deadlines | Execution is bounded. `admit` without `deadline_seconds` gets `AGENTFABRIC_DEFAULT_DEADLINE_SECONDS` (3600); above `AGENTFABRIC_MAX_DEADLINE_SECONDS` (86400) is `422 invalid_deadline`; an existing job deadline is immutable. `AGENTFABRIC_ALLOW_UNBOUNDED_EXECUTION=1` is the only way to run without one (local development; refused in production). A runner that renews its lease forever is still stopped by the deadline. |
| Provider account | Storing a Stripe credential calls the provider's `GET /v1/account` and records the account the PROVIDER reports (`account_verified: true`). A stated `account_id` the provider contradicts is `422 provider_account_mismatch`; a credential the provider rejects is `422 credential_rejected_by_provider`; if the provider cannot be asked the credential is stored UNVERIFIED. A contract's `provider_account` requirement on an unverified account is UNKNOWN (`provider_account_unverified`), never PASS. |
| High assurance | A suite verified with a WORKSPACE credential (not the shared dev provider) must declare `provider_account` and `environment` on every mandatory Stripe-object assertion, plus an `authority` binding; otherwise `insufficient_evidence`. |
| Provenance | Facts carry `provenance: runner_reported, independently_verified: false, attested: false`; registered artifacts carry `provenance: runner_published, integrity_verified: true, business_outcome_verified: false`. Nothing that decides assurance reads runner facts (asserted by a test). |
| Migration | 16 (additive): `workspace_secrets.account_verified`, `account_verified_at`. |

## Unresolved / not claimed
* Verified results for this revision (local): studio suite 389 tests OK on SQLite and on PostgreSQL 16, core suite OK, OpenAPI current.
* AF-A01..A06: the independent acceptance kit (`afaccept`) was NOT available, so the original reproducers were NOT run: **BLOCKED**.
* Real Stripe, GitHub Actions, AWS S3: not exercised. Financial/amount quotas: not implemented.
* Fencing never retracts a dispatched effect; a delayed request beyond the quiescence window is a documented, risk-accepted gap.
* Cross-host resume of an unsealed in-flight scenario run still refuses (`RunStateUnavailable`).
* Lease/ownership of Go's *own* state, performance, and independent acceptance are Codex's.


## Remaining source-level acceptance concerns (OBSERVED on `4f5f962`; not corrected, deliberately)
Probes: `AGENTFABRIC_REQUIRE_FULL=1 python -m unittest studio_tests.probe_baseline -v 2>&1 | grep '^PROBE'` (SQLite; add
`AGENTFABRIC_TEST_DATABASE_URL=... AGENTFABRIC_STUDIO_TEST_BACKEND=postgres` for PostgreSQL). They only RECORD behaviour; both engines gave
identical observations. Raw output: `evidence-pr13/probes-{sqlite,postgres}.log`.

| # | Concern | Observed | Disposition |
|---|---|---|---|
| 1 | Deadline during artifact upload and final registration | **P1a** upload AFTER the deadline: `200`, object stored. **P1b** registration started after the deadline: `409 deadline_exceeded`. **P1c** deadline passing DURING verification (after the early check, before the fenced insert): `200`, artifact registered. | Confirmed gap. Needs a deadline check in the upload handler and inside the final registration transaction. Not fixed. |
| 2 | Integrity verified at registration vs current integrity | **P2** after the stored bytes were damaged post-registration, `GET /v1/artifacts/{id}` still returns `integrity_verified: true`; the store itself reports `corrupt`; no endpoint re-verifies current integrity. | Confirmed: the label means "verified when registered", not "intact now". Needs a re-verify endpoint or a renamed/timestamped field; consumers must re-hash before trusting. Not fixed. |
| 3 | High-assurance requirements when `require_object_authority` is disabled | **P3** workspace credential, contract with no `authority`, no `provider_account`, no `environment`: threshold true => `insufficient_evidence`; threshold false => `pass`. The workspace-credential identity requirement sits inside the same switch. | Confirmed bypass: the single opt-out disables the account/environment requirement too. Needs the identity requirement to be independent of the object-authority opt-out. Not fixed. |
| 4 | Safe Go recovery after the queue reassigns an expired lease | **P4a** old runner (epoch 1) after reassignment: `state` 409 `lease_lost`; `dispatch/begin` 409 `lease_lost`; artifact announce 409 `lease_lost`; `complete` for an in-flight attempt `200` flagged `stale_completion`. **P4b** new owner (epoch 2) admits a NEW incarnation `200`; `begin` for the same operation returns `replay` because the stale completion was recorded. | Behaviour is consistent and fails closed. NOT covered by probes: an old container that is still running, and an in-flight request whose completion NEVER arrives (the operation then stays `unresolved_effect` until reconciled). A Go-side recovery protocol (kill/reap incarnation A before admitting B, report `uncertain`) must be exercised in the real Python-Go integration test. |

AF-A01..A06 remain **BLOCKED** until the original acceptance kit is available.
