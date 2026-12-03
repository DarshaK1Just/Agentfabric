# Unified evidence and intelligence (M4)

One relationship model over what is already stored, no new graph database. Deterministic rules only: no model is called, so
nothing here can invent a cause. Every result carries its supporting spans, the alternatives it did not rule out, uncertainty
and next steps. "Observed" (telemetry), "intact" (evidence integrity) and "verified" (independent read-back) are separate
statements in every response.

## Relationship model (`intel_*`, migration 21)
Projected incrementally from native spans, **off the ingest path** (ingestion is unchanged). **Ownership (AF-M4-01):** each trace is
projected under its own lock; inside it the checkpoint is read again, so two runs that selected the same pending work cannot both
count it, and checkpoints only move forward in the same transaction as the counters. Projection runs only on
`POST /v1/intelligence/project` (operator, bounded; call again while `complete` is false). **Reads never project**: they return the
model as it is plus `projection.{complete, traces_remaining}` so staleness is visible. A child whose parent has not arrived is parked
and its edge created when the parent does. Entities: service, model, tool, dependency. Edges: observed service-to-service calls with
call, error and duration totals. Versions: first/last seen per service version, plus one row per (service, version, **trace**) with the
trace's root operation as its stratum. `GET /v1/intelligence/graph`. Tenant-scoped.

## Vertical slices
| Route | What it answers |
|---|---|
| `GET /v1/intelligence/traces/{id}/investigation` | ranked hypotheses (category, supporting spans, alternatives, next steps, rule-based strength, never a calibrated probability), error origins, contradictions, missing telemetry, linked incidents/executions. `cause` is always `not_established`. Reads stored spans only. |
| `GET /v1/intelligence/changes` | per version change, three separate things: **predicted_impact** (graph reachability, not measured); **observed_impact** (an *observational* comparison, never causal: unit is the **trace**, stratified by root operation so a different traffic mix is not mistaken for a regression, restricted to the overlap when both versions served at once (`contemporaneous_versions`) and labelled time-confounded otherwise, status `insufficient_evidence` below 30 traces per version, `workload_not_comparable` when strata do not overlap, `confounded_by_concurrent_changes` when another service changed within the hour, else `regression_signal` / `improvement_signal` / `no_difference_detected`, with adjusted risk difference and interval); **experimental_impact** (always `none_linked`: no controlled evaluation is linked). Targeted regression cases are representatives, none replayed. (AF-M4-03) |
| `GET /v1/intelligence/traces/{id}/assurance?binding=` | four statements: observed outcome (`success_claimed` only with no error **and** no observed gap; `indeterminate` for incomplete or truncated traces), evidence completeness (`no_gaps_observed` at best, `proven_complete` is always false: telemetry cannot prove nothing is missing), evidence integrity, and the independent outcome. The independent outcome comes **only** from a recorded verification read made through an explicit binding whose connector authority is current; the route reads no provider. Without a binding it says `binding_required`. (AF-M4-02) |
| `POST/GET/DELETE /v1/intelligence/bindings` | explicit, audited, operator-created authorization of one connector object as the independent source for traces carrying an identifier attribute. Needs a connector granted L3 with current authority; stops counting when that authority changes (the connector's fingerprint no longer matches). Observation-only connectors cannot back a binding. |
| `GET /v1/intelligence/traces/{id}/verification-evidence` | immutable verification reads (provider account and environment reported, object, identifier, observed state, trace snapshot, plan step), each with a recomputed integrity flag. |
| `GET /v1/intelligence/optimization` | latency concentration, model comparison (tokens, not cost), parallelization candidates with assumptions, retry patterns. `auto_apply: false`; evaluate first. |

## Evaluation against withheld labels (`benchmarks/intelligence_eval.py`)
Data: Ecosystem Lab v2, **100,000 synthetic episodes** (25 conditions). The oracle is read only to score; the product receives
OTLP traces. Independent outcomes come from a separate stateful HTTP provider (state taken from the oracle's provider state)
read through the M3 read-only connector. The scenario-to-category map was fixed before the first run. Rules were adjusted using
seed 1 only (a smoke run); the numbers below are three **held-out** seeds (2, 3, 4), 1,000 stratified episodes each (40 per
condition), raw files in `benchmarks/results/`. A first held-out run was discarded: the product's default read rate limit
answered 429 to over half the requests and the harness silently scored them as misses; the harness now fails on any
non-200 and the evaluation deployment raises the limits.

| Measure | Seed 2 | Seed 3 | Seed 4 |
|---|---|---|---|
| Root-cause service top-1 / top-3 (n=560) | 1.000 / 1.000 | 1.000 / 1.000 | 1.000 / 1.000 |
| Trivial baseline (first error span's service) top-1 | 1.000 | 1.000 | 1.000 |
| Failure-category top-1 (n=920) | 0.646 | 0.651 | 0.644 |
| Healthy / large-history episodes with no false diagnosis (n=80) | 80 | 79 | 80 |
| Report-vs-provider mismatch: precision / recall (200 positives, 800 negatives) | 1.0 / 1.0 | 1.0 / 1.0 | 1.0 / 1.0 |

Reading the table honestly:
- **Service localization does not separate AgentFabric from a trivial baseline on this data.** The synthetic call trees put
  errors at a leaf, so both get 100%. This is no evidence of an advantage.
- **Category accuracy is high where telemetry carries the signal** (credential, policy, cancellation, schema, connection reset,
  resource, queue delay and noisy neighbor, missing telemetry, rate limit and dependency/storage/timeouts at 0.93-1.00) and **0.0
  where it does not**: false success, partial commit, stale data and duplicate delivery produce healthy-looking spans, and clock
  skew and late delivery are not visible as parent/child violations in this data. Detecting those needs an independent provider.
- **Mismatch precision/recall of 1.0 measures the read-back mechanism, not discovery power**: the provider state is the oracle's
  own, served by a separate object. It shows false success, partial commit, stale data, ambiguous result and cancelled are flagged
  when a provider is bound, and that none is flagged without one (those episodes stay `unverified`).
- `stream_interrupted` scores 0.06 because in most families there is no model span, so the rule files it under tool/provider
  failure; that is partly label ambiguity, left as measured. `dependency_error` and `storage_unavailable` have similar ambiguity.
- One healthy episode in 240 was flagged by the robust queue-wait threshold.

## Not claimed
Real production data, logs and metrics correlation (not ingested), calibrated confidence, AI-generated diagnosis (none exists),
cost per verified task (no price table), root-cause accuracy on real microservice failures (RCAEval not run), a competitive
advantage, or independent review.
