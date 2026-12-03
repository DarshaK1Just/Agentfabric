# Evidence gaps and authorized verification planning (interface contract, NOT implemented)

Connects M3 (connectors with explicit capability grants) to M4 (what the evidence cannot yet establish). Defines an interface only.
No route below exists yet; no broad subsystem is to be built until Studio and the evaluation contract have consumed this shape.

## Evidence gap
A statement of what is missing for a claim to be established, derived from stored evidence only (never inferred from a model).
Kinds: `missing_spans` (orphan parents, no root), `contradictory_timestamps`, `no_independent_outcome` (success observed, no provider
binding), `unconfirmed_at_provider` (provider state unknown or pending), `provider_unavailable`, `provider_authority_unverified`,
`identifier_not_in_telemetry`. Each gap names the claim it blocks (`business_outcome`, `root_cause`, `completeness`), why it matters,
and the verification options that could resolve it. A gap is never a finding about the application.

## Verification plan
A **proposal** listing read-only steps, each tied to a specific connector instance and capability:
- `action` is one of `readonly_provider_read`, `await_late_telemetry`, `ask_exporter_owner`, `human_review`. Only the first touches a
  provider; it is a GET/HEAD read through a connector whose instance holds an **L3 grant** with a **verified provider account**.
- `side_effects` is always `none`; no step repeats, retries, cancels or writes an operation. Lost or missing telemetry never
  becomes a retry.
- Every step carries `can_run` and `blocked_by` (no L3 grant, authority unverified, identifier absent, credential expired).
- Steps start `authorization.state = not_requested`. Running one needs an explicit operator approval, recorded in the audit log with
  who, when and which step; approval is per step and expires. Reading the plan, or the gap list, runs nothing.
- Results of an executed step are new, separately labelled evidence (`independent_outcome`, with provider, object, identifier and the
  read time). They never rewrite the telemetry verdict; a changed conclusion is a new, dated assessment.

## Proposed routes (not present in the OpenAPI document)
| Route | Meaning |
|---|---|
| `GET /v1/intelligence/traces/{id}/evidence-gaps` | gaps plus a `proposed` plan; read-only, reader role |
| `POST /v1/intelligence/verification-plans/{plan}/steps/{step}/approve` | operator approves one step (audited) |
| `POST /v1/intelligence/verification-plans/{plan}/steps/{step}/execute` | runs an approved read-only step; operator role; idempotent per step |

Machine-readable shape: `docs/contracts/evidence-gap-verification-plan.schema.json` (JSON Schema 2020-12).

## Invariants to test when implemented
1. A plan with no L3-granted connector has every provider step `can_run=false` and nothing executes.
2. Execute without approval is refused and audited; approval of step A cannot run step B; expired approval is refused.
3. Only GET/HEAD requests reach the provider (the connector client already refuses other methods); zero writes recorded.
4. Tenant isolation: another workspace's connector or trace is 404.
5. An unavailable provider yields `unverified` with the reason, never a verdict.
