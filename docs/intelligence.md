# Unified evidence and intelligence (M4)

One relationship model over what is already stored, no new graph database. Deterministic rules only: no model is called, so
nothing here can invent a cause. Every result carries its supporting spans, the alternatives it did not rule out, uncertainty
and next steps. "Observed" (telemetry), "intact" (evidence integrity) and "verified" (independent read-back) are separate
statements in every response.

## Relationship model (`intel_*`, migration 20)
Projected incrementally from native spans, **off the ingest path** (ingestion is unchanged): per-trace checkpoints advance in
the same transaction as the counters, so each span is counted exactly once; a child whose parent has not arrived is parked and
its edge is created when the parent does. Entities: service, model, tool, dependency. Edges: observed service-to-service calls
with call, error and duration totals. Versions: first/last seen per service version. `GET /v1/intelligence/graph`.
Tenant-scoped; a read projects pending spans first (bounded) and reports whether it is complete.

## Vertical slices
| Route | What it answers |
|---|---|
| `GET /v1/intelligence/traces/{id}/investigation` | ranked hypotheses (category, supporting spans, alternatives, next steps, rule-based strength, never a calibrated probability), error origins, contradictions (masked failure, child outside parent window), missing telemetry, links to telemetry incidents and executions. `cause` is always `not_established`. |
| `GET /v1/intelligence/changes` | detected version changes; **predicted** impact (callers/callees by graph reachability) and **established** impact (before/after span error rates, two-proportion z, minimum 30 spans per version, `insufficient_evidence` otherwise) are separate fields; targeted regression cases (one failing and one passing representative per distinct observed path), none replayed. |
| `GET /v1/intelligence/traces/{id}/assurance` | observed outcome vs integrity vs independent read-only provider read-back. Provider state classes: success, failure, unknown, other (never rounded). Discrepancies: success claimed but provider disagrees, failure reported but effect present, outcome unconfirmed. `repeat_guidance` never advises repeating on telemetry alone. |
| `GET /v1/intelligence/optimization` | latency concentration, model comparison (tokens, not cost: no price table), parallelization candidates with an upper-bound saving and stated assumptions, retry patterns. `auto_apply: false`; must be evaluated against quality, correctness and safety first. |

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
