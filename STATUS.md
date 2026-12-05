# Status: finite AgentFabric V1 qualification complete — STOP

Backend branch `codex/product-convergence-rc` is reviewable as draft PR #22; Studio branch `codex/m5-integrated-studio` is draft PR #7. Worktrees: `/home/ai/.codex/worktrees/agentfabric-product-convergence/AgentFabric` and `/home/ai/.codex/worktrees/agentfabric-studio-m5/agent-reliability-studio`. The accepted runtime backend is `3ead4b1c698b638bf7d1ebf57a3c0bc477b8b71d`; later backend commits change only evaluation harness and release artifacts. The final exact backend, Studio and Go assembly heads, runner-source ancestor, binary hash and archive hashes are in the latest `/home/ai/Documents/ChatGPT/AgentFabric/AgentFabric-Integrated-RC-<backend-short-sha>/RELEASE_MANIFEST.json`. Verify `git status --short`, `git rev-parse HEAD` and PR CI before independent review. Never use an older manifest after a new commit.

The exclusive finite benchmark campaign has finished and its task-owned API, PostgreSQL, Studio and provider processes are stopped; unrelated host services were untouched. Three short integrated 1K ingestion/query/mixed repetitions passed; clean 100K/40 **failed** with 72 unsent and eight uncertain timeouts, while all 453,144 acknowledged spans were verified. Authenticated desktop/mobile browser and bounded encrypted-restore drills passed with stated limits; synthetic held-out intelligence matched a simple root-cause baseline and had category misses. `docs/product-convergence/FINAL_V1_QUALIFICATION.md`, `REQUIREMENT_TEST_MATRIX.md` and the checksummed raw evidence archive are the authoritative handoff. Local synthetic demo PASS; restricted pilot BLOCKED; unrestricted production FAIL qualification. Original AF-A/H and GR independent probes remain for a separate reviewer. No more implementer load, feature or architecture campaign is authorized under this finite assignment.

## Claude's verified handoff (preserved below)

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

## Verification (CI on GitHub's runners; nothing was executed on the benchmark host)
Code verified at: M3 `f6a7654`, M4 `a2cb0f6`, evidence gaps `5db980d` (later commits on that branch are documentation only; the pull request head is authoritative). All checks green on each (verify 3.11/3.12/3.13, image, studio 3.11/3.12), read from the
unittest summary by `scripts/check_unittest_result.py` (exit 0, bare `OK`, none skipped, at least 400 tests). On the evidence-gap head: core 166 tests;
Studio 517 on SQLite and 517 on PostgreSQL 16, preceded by the end-to-end demonstration (`examples/unified_reliability_demo.py`, 2.1 s) which passed all its assertions. That run exercised, on both engines: migrations through 23, the populated-schema upgrade (PostgreSQL
test from versions 16-22; SQLite from 16, populated 17 and older), encrypted recovery of observations, invalidations, verification evidence, plans and
bindings, projection concurrency, connector authority changes, durable ingestion with resume, incomplete evidence and approval-gated planning, and the
tenant-isolation sweep.

CI history worth keeping: the first M3 run failed only because the old grep guard matched the passing test name `..._cannot_be_skipped_...`; the first
M4 run failed on a real gap (verification-evidence answered 200 for another tenant's trace; fixed in `d286b69`); the first PostgreSQL run in CI failed on
three of my tests calling `commit()` on the autocommit test connection (fixed). No assertion was weakened.

**Demonstration result (CI, `5db980d`):** connect (health check reported as reachability only, not integration) -> observe (42 order records stored, repeat
pull stored none twice, observation conferred no authority) -> verification authority established from the provider's own account and explicitly bound ->
diagnose (failing payments service named, class `tool_or_provider_failure`, medium rule-based strength, cause not asserted) -> missing evidence (success
claimed, business outcome unestablished, read-only step proposed) -> approve then execute (execution without approval refused) -> outcome established (the
application claimed success, the independent read found `pending_review`; a reported failure whose charge had gone through was flagged and a retry advised
against; an incomplete trace was never a success) -> change impact (`regression_signal`, sequential before/after, 0 of 35 traces failing before and 18 of 38
after, labelled observational, experimental impact `none_linked`). The product sent no write to the business service. The business system is a local test
double, so this shows the mechanism, not integration with a real provider.

**Not verified:** nothing has run on the benchmark host or locally since the window opened; the development-split evaluation has not run (needs the Lab
data and the host) and its harness has never executed; no held-out test; no independent review.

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
