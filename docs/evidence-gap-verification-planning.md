# Evidence gaps and authorized verification planning (implemented slice, migration 23)

Connects connectors, with explicit evidence-bound capability grants, to intelligence (what the evidence cannot establish). Schema:
`docs/contracts/evidence-gap-verification-plan.schema.json`. Code: `agentfabric/studio/evidence_gaps.py`, `verification.py`.

## Evidence gap
What is missing for a conclusion to be established, derived from stored evidence only (never from a model). Kinds:
`missing_spans`, `contradictory_timestamps`, `no_independent_outcome`, `unconfirmed_at_provider`, `provider_unavailable`,
`provider_authority_unverified`, `identifier_not_in_telemetry`. Each gap names what it **blocks** (`business_outcome`, `root_cause`,
`completeness`), why that matters, and which step kinds could resolve it. A gap is never a finding about the application. A trace that
already shows a failure raises no gap asking to confirm success.

## Verification plan
A plan is a proposal of bounded, read-only steps. Step actions: `readonly_provider_read`, `await_late_telemetry`, `ask_exporter_owner`,
`human_review`. `side_effects` is always `none`. Only `readonly_provider_read` touches a provider: one GET through a connector that is
**granted L3 with current authority**, under an explicit **verification binding** (see below). Lost or missing telemetry never becomes a
retry, and nothing repeats, cancels or writes a business operation. The two manual actions cannot be approved or run here.

Every step carries `can_run` and `blocked_by` (`no_l3_grant`, `authority_unverified`, `identifier_absent`, `credential_expired`,
`not_authorized`, `provider_unavailable`, `manual_action`, `plan_expired`), **re-derived each time it is read** from the connector's
present authority, never trusted from when the plan was made.

**Abstention.** If a blocking gap exists and no authorized, currently valid step can resolve it, the report sets
`abstention.abstained = true` with reasons. It does not guess, and observation-only connectors never appear as verification steps.

## Routes
| Route | Role | Meaning |
|---|---|---|
| `GET /v1/intelligence/traces/{id}/evidence-gaps` | reader | gaps, abstention and a **proposed** plan (`plan_id: null`); saves and runs nothing |
| `POST /v1/intelligence/traces/{id}/verification-plans` | operator | saves the plan pinned to the trace watermark; expires in 24 h; authorizes nothing |
| `GET /v1/intelligence/verification-plans/{plan}` | reader | plan with live `can_run` and recorded results |
| `POST .../steps/{step}/approve` | operator | approves exactly this step for one hour; re-checks authority now; audited (denials too) |
| `POST .../steps/{step}/execute` | operator | runs one approved step; re-checks authority again; idempotent; audited |
| `GET /v1/intelligence/traces/{id}/verification-evidence` | reader | immutable verification reads with recomputed integrity |
| `POST/GET/DELETE /v1/intelligence/bindings` | operator / reader | the explicit authorization of a connector object as an independent source |

`GET .../investigation` and `GET .../assurance` carry `open_evidence_gaps` (kind and what each blocks).

## Bindings
A binding says: for traces carrying attribute A, object O of connector C describes the outcome; state field F equal to E means success
(plus optional failure and unknown state values). It is created by an operator, audited, and refused unless the connector is granted L3
with current authority and declares the object. It records the connector's **fingerprint** (manifest digest, endpoint, credential
revision, expected account and environment). If any of those change, the connector expires, or the provider reports another account,
the binding stops counting (`binding_not_valid`) and earlier reads no longer count as verification (`authority_changed_since_read`).
A new, explicit binding is the way back; authority never revives silently.

## Results are new evidence
An executed provider read appends a row to `verification_evidence` (provider account and environment as the provider reported them,
object, identifier, observed state and class, the trace snapshot it was made for, plan and step ids, evidence hash). Rows are never
updated; a later read is another row, and a refused or unavailable read is recorded as such. A telemetry re-check stores its comparison
(watermark at plan time and now, gaps now, whether the gap closed) in the step result. Neither rewrites a telemetry verdict.

## Invariants covered by `studio_tests/test_evidence_gaps.py` (SQLite, run before the benchmark window opened)
Nothing runs without approval and the provider is not contacted; an approved step reads once and a second execute returns the stored
result without another read; approving step A does not authorize step B; viewers cannot create, approve or execute; changed authority
between approval and execution stops the step before any read; expired approval and expired plan are refused; an unreachable provider
ends in a recorded failure and a new gap, not a retry; manual steps cannot be approved; plans are tenant-scoped; an observation-only
connector never becomes a step; reported steps conform to the published schema's enumerations; zero writes reach the provider.
**Not yet run on PostgreSQL** (static review only), and not run in the full suites.
