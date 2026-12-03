# Status: AgentFabric backend, Claude track (M1, M3, M4, evidence gaps)

Frozen release `ead77ac` is unchanged. M1 `b239110` is frozen (Codex's M2 baseline) and was not modified. Nothing here is independently
reviewed. **No test, benchmark, server, worker or database container is running or is to be started until Codex releases the host.**

## What changed in this round (source-review findings, each reproduced by a targeted test before the change)
| Finding | Reproduced as | Fixed in |
|---|---|---|
| AF-M4-01 overlapping projection runs double-counted | two runs selected the same pending traces; spans 2 vs 1, input tokens 200 vs 100 | `770a35e` per-trace ownership lock, in-lock checkpoint re-read, monotonic checkpoint; reads no longer project |
| AF-M4-02 assurance completeness and authority | success inferred from root presence; ad hoc provider reads | `cfdadca` bindings, four-statement assurance, immutable verification evidence |
| AF-M3-01 connector authority lifecycle | grants survived endpoint, credential, manifest and account changes | `1c315b3` fingerprint-bound grants, invalidation, expiry, live provider-account check, connection-level egress, response/limit bounds |
| AF-M3-02 pull stored nothing | pull only counted | `1c315b3` durable, deduplicated, checkpointed, resumable observations with provenance |
| AF-M4-03 change-impact validity | span-level rates, correlated errors, no workload or confounder control | `36610cd` trace-level, stratified, contemporaneity and concurrent-change aware; observed vs experimental separated |
| Evidence-gap vertical slice | interface only | `56e8b16`, later commits on `claude/m4-evidence-gaps` (migration 23) |

## Verification actually performed (all local, SQLite only, targeted modules, **before** the benchmark window began)
`test_connectors` (49 tests with migrations/contract), `test_intelligence` + `test_contract` + `test_native_migration` (39), `test_evidence_gaps`
(19 with contract) passed on the code heads named above. Each finding has a test that failed on the old behaviour and passes on the new.
**Not verified:** the full SQLite, PostgreSQL and core suites on any of the new heads; PostgreSQL has not executed migrations 20-23 or any code
that uses them (SQL was reviewed statically for the two classes of PostgreSQL defect found last time: unqualified upsert columns and integer
flags in `CASE WHEN`); the final evidence-gap edit (a reported failure with a usable binding proposes a read) and the rewritten evaluation
harness have **not been executed at all**; CI for the new commits has not been read.

## Measured and preserved (synthetic Lab, unchanged by this round)
Root-cause service top-1 100% **equal to the trivial baseline, not an advantage**; failure-category top-1 about 64.5%; telemetry-invisible
conditions 0% from telemetry alone; mismatch precision/recall 1.0 only with a bound read-back. The earlier 429-contaminated run is INVALID
(`benchmarks/results/INVALID_429_contaminated.md`, raw files unrecoverable). Those results were produced against the pre-correction API and must
be rerun, not cited, for the corrected revisions.

## Next evaluation
`docs/intelligence-qualification-campaign.md` (revision-bound sealed manifests, tenant-disjoint splits, exclusive-create raw results, gated test
split, baselines, evidence-sufficiency and abstention criteria, RCAEval licence MIT per its card). Not run.

## Blockers
Host window held by Codex; logs and metrics ingestion; RCAEval beyond one case (and metric/log signals unsupported); OAuth, mTLS, streams, batch
import, custom adapters, live MCP/A2A; L4/L5 unbound; the six-query-per-span ingest path untouched; AF-A01..A06 BLOCKED pending the original
acceptance kit; no independent review; no production-readiness or competitive claim.
