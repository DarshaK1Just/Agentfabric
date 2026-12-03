# Studio integration contract (backend M1 + M3 + M4)

Source of truth for shapes: `docs/openapi.json` (CI diffs it against the running app). Revisions: see the table; the M4 head is the head
of its pull request. Do not build Studio screens against anything not listed as **stable** or **provisional** below.

| Layer | Branch | Revision | Stability |
|---|---|---|---|
| M1 native telemetry (frozen, accepted as Codex M2 baseline) | `claude/m1-native-correctness` (PR #17) | `b239110b433051bafba026319ff5d03cb44edec9` | **stable** |
| M3 connectors | `claude/m3-connectors` | `4ce9603` (before merge into M4: see PR) | provisional |
| M4 intelligence | `claude/m4-intelligence` | PR head | provisional |
| Evidence gaps / verification plans | none | none | **proposal only** (`docs/evidence-gap-verification-planning.md`) |

Schema version 20 (migrations 17-20). Frozen release `ead77ac` is unchanged.

## Endpoints
**Telemetry (stable).** `POST /v1/otlp/v1/traces` (native, partial success); `POST /v1/otlp/legacy/v1/traces` (deprecated, single-agent);
`GET /v1/telemetry/traces/{id}?limit&after&watermark`, `GET .../verify`; `GET /v1/telemetry/incidents`, `GET .../{id}`.
Semantics in `docs/native-telemetry-contract.md`. A client walks a trace by pinning `watermark` and following `next_after`; membership is a
snapshot, source/conflict metadata is not.

**Connectors (provisional).** `POST /v1/connectors/catalog/import`, `GET /v1/connectors/catalog`, `GET /v1/connectors/counts`,
`GET|POST /v1/connectors`, `GET|DELETE /v1/connectors/{id}`, `POST /v1/connectors/{id}/{check|pull|verify|grant}`,
`POST /v1/connectors/{id}/webhook` (HMAC, no API key). Semantics and the unsupported list in `docs/connector-sdk.md`.

**Intelligence (provisional).** `POST /v1/intelligence/project`, `GET /v1/intelligence/graph`,
`GET /v1/intelligence/traces/{id}/investigation`, `.../assurance?provider&object&id_attribute&field&expected`,
`GET /v1/intelligence/changes`, `GET /v1/intelligence/optimization`. Semantics and measured limits in `docs/intelligence.md`.

## Rules Studio must follow when rendering
1. Never merge the three outcome words: `observed_application_outcome` / `verdict` (telemetry), `evidence_integrity` / `integrity_verified`
   (evidence), `independent_outcome` (provider read-back). `business_outcome` is `unverified` on every telemetry object.
2. `cause` is always `not_established`; show hypotheses as "consistent with", with their `evidence`, `alternatives`, `next_steps` and the
   `uncertainty` list. `strength`/`confidence` are rule-based and **not calibrated probabilities**; do not render them as percentages.
3. Connector counts are five different numbers (`discoverable`, `schema_valid`, `authenticated`, `executed`, `verified`, plus
   `connected`); never show a catalog entry as a working integration. Show `granted_levels`, never `declared_level`, as what the
   connector may do. Show `blocked` for an L4/L5 grant attempt.
4. Render unsupported states honestly: no logs/metrics, no OAuth/mTLS/stream/batch, no project scoping, no calibrated confidence.
5. `predicted_impact` and `established_impact` are separate panels; `established_impact.status` may be `insufficient_evidence`.
6. Optimization items have `auto_apply: false` and `before_adoption` text; never present them as applied or tested.
7. `projection.complete=false` means reads are partial; show it. Reads may return 429 under the per-key limiter; handle it.
8. Enumerations that may grow: `discrepancy`, `independent_outcome`, `repeat_guidance`, hypothesis `category`; render unknown values verbatim.
