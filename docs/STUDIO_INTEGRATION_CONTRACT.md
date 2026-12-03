# Studio integration contract (backend M1 + M3 + M4 + evidence gaps)

Source of truth for shapes: `docs/openapi.json` (CI diffs it against the running app; **it must be regenerated and checked once the
benchmark window releases the host, see Open items**). Revisions are in each pull request; the head of a stacked pull request is the
revision to build against. Do not build screens against anything not listed as **stable** or **provisional**.

| Layer | Branch | Stability |
|---|---|---|
| M1 native telemetry (frozen, accepted as Codex M2 baseline) `b239110b433051bafba026319ff5d03cb44edec9` | `claude/m1-native-correctness` (PR #17) | **stable** |
| M3 connectors (with authority lifecycle and durable evidence) | `claude/m3-connectors` (PR #19) | provisional |
| M4 intelligence (projection ownership, bindings, change impact) | `claude/m4-intelligence` (PR #20) | provisional |
| Evidence gaps and verification planning | `claude/m4-evidence-gaps` (stacked on M4) | provisional |

Schema version 23 (17 telemetry, 18 watermark/conflicts/incidents, 19 connectors, 20 connector lifecycle and evidence, 21 intelligence
projection, 22 bindings and verification evidence, 23 verification plans). Frozen release `ead77ac` is unchanged. Migrations 19-23 exist
only on these unmerged branches and have never been applied outside tests; 21 was renumbered from 20 and edited before any release.

## Endpoints
**Telemetry (stable).** `POST /v1/otlp/v1/traces` (native, partial success); `POST /v1/otlp/legacy/v1/traces` (deprecated, single-agent);
`GET /v1/telemetry/traces/{id}?limit&after&watermark`, `.../verify`; `GET /v1/telemetry/incidents[/{id}]`. See `native-telemetry-contract.md`.

**Connectors (provisional).** `POST /v1/connectors/catalog/import`, `GET /v1/connectors/catalog`, `GET /v1/connectors/counts`,
`GET|POST /v1/connectors`, `GET|PATCH|DELETE /v1/connectors/{id}`, `POST .../{check|pull|verify|grant}`, `GET .../{invalidations|observations|exchanges}`,
`POST .../webhook` (HMAC, no API key). See `connector-sdk.md`.

**Intelligence (provisional).** `POST /v1/intelligence/project` (operator), `GET .../graph`, `GET .../traces/{id}/investigation`,
`.../assurance?binding=`, `.../evidence-gaps`, `.../verification-evidence`, `POST .../traces/{id}/verification-plans`,
`GET .../verification-plans/{id}`, `POST .../verification-plans/{id}/steps/{step}/{approve|execute}`, `GET .../changes`, `GET .../optimization`,
`GET|POST|DELETE .../bindings`. See `intelligence.md`, `evidence-gap-verification-planning.md`.

## Breaking differences from the first M3/M4 checkpoints (`4ce9603`, `4d8ac83`)
1. **Reads no longer project.** `graph`, `changes` and `optimization` return the model as it is plus `projection.{complete, traces_remaining}`;
   an operator calls `POST /v1/intelligence/project` (repeat while `complete` is false). Show staleness; never imply the model is current.
2. **Assurance takes `binding`, not `provider/object/id_attribute`**, and never reads a provider. Without a binding: `independent_outcome:
   unverified`, `reason: binding_required`. The independent outcome exists only after an approved verification step recorded a read.
3. **Assurance has four statements**: `observed_application_outcome` (`success_claimed` only with no error and no observed gap;
   `indeterminate` for incomplete or truncated traces, with `observed_outcome_reason`), `evidence_completeness` (`proven_complete` is always
   false), `evidence_integrity`, `independent_outcome`. New: `authority_current`, `verification_evidence_id`, `evidence_stale_for_trace`,
   `bindings_available`, `open_evidence_gaps`.
4. **Change impact**: `established_impact` is removed. Use `predicted_impact`, `observed_impact` (observational; `unit: trace`, `design`,
   `status`, `causal_status: not_established`, adjusted risk difference, `concurrent_changes`) and `experimental_impact` (always `none_linked`).
   New statuses: `workload_not_comparable`, `confounded_by_concurrent_changes`; `regression_established` no longer exists.
5. **Connectors**: `executed` means a data exchange (pull or webhook) completed, not a health check; L2 needs such an exchange. Any change to
   endpoint, credential, expectations or manifest invalidates grants back to L1 (`config_revision` increments). `authority.valid_as_verifier`
   and `authority.problems` say whether a connector may currently act as a verifier. `pull` returns `pull.{status, new_records, changed_records,
   duplicate_records, rejected_records, resumed}` and `pull_resumable` shows an interrupted pull.

## Rules Studio must follow when rendering
1. Never merge the outcome words: observed (`verdict`, `observed_application_outcome`), completeness, integrity (`integrity_verified`), and
   `independent_outcome`. `business_outcome` is `unverified` on every telemetry and connector-observation object.
2. `cause` is always `not_established`; show hypotheses as "consistent with" with `evidence`, `alternatives`, `next_steps`, `uncertainty`.
   `strength` and `confidence` are rule-based, **not calibrated probabilities**; never render them as percentages.
3. Connector counts are different numbers (`discoverable`, `schema_valid`, `connected`, `authenticated`, `executed`, `verified`); show
   `granted_levels`, never `declared_level`, as what a connector may do; show `blocked` for L4/L5; show `authority.problems`.
4. Render unsupported states honestly: no logs/metrics, no OAuth/mTLS/streams/batch, no project scoping, no calibrated confidence, no L4/L5.
5. Predicted, observed and experimental impact are three panels; `observed_impact.status` may be `insufficient_evidence`, `workload_not_comparable`
   or `confounded_by_concurrent_changes`, and the caveat text must be shown.
6. Optimization items have `auto_apply: false` and `before_adoption`; never present them as applied or tested.
7. Evidence-gap plans: show `abstention` when set; show `can_run` and `blocked_by`; a step needs explicit operator approval (expires in one
   hour); executing is idempotent; show results as new evidence with their ids, never as an edit of the telemetry verdict.
8. Enumerations that may grow: `discrepancy`, `independent_outcome`, `repeat_guidance`, hypothesis `category`, gap `kind`, step `blocked_by`;
   render unknown values verbatim. Reads may return 429 under the per-key limiter; handle it.

## Open items (not done: the benchmark window forbids running anything)
- `docs/openapi.json` was regenerated and `studio_tests.test_contract` passed at each code head before the window opened (M3 `1c315b3`,
  M4 `cfdadca`, evidence gaps `56e8b16`); later commits are documentation only. It has not been re-checked on the merged final heads.
- The full SQLite, PostgreSQL and core suites have **not** been run on any of these heads. PostgreSQL has not executed migrations 20-23
  or the code that uses them (static review only). Only targeted SQLite modules ran, and they passed.
