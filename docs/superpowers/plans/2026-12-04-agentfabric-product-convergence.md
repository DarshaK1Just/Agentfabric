# AgentFabric Product Convergence Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Produce an isolated, reproducible AgentFabric release candidate that combines verified M1–M4, evidence gaps, M2 persistence, and a real authenticated Studio journey.

**Architecture:** Start from evidence-gap PR #21, which already contains M1, M3 and M4, then merge M2 without changing Claude's contracts. Add differential persistence and integrated journey tests. Update Studio against the generated OpenAPI contract through its existing same-origin proxy. Package exact revisions and evidence; keep production acceptance separate.

**Tech Stack:** Python/FastAPI, SQLite/PostgreSQL 16, TypeScript/Svelte Studio, Bun/Playwright, Go Runner.

**Spec:** `docs/STUDIO_INTEGRATION_CONTRACT.md`, `docs/native-telemetry-contract.md`, `docs/evidence-gap-verification-planning.md`, and the 2026-12-04 product-convergence assignment in this task.

## Global Constraints

- Preserve frozen release `ead77ac` and Go Runner `0d26eed8b58c5b6d949c8e00686e9576934dc3cd`.
- No public deployment, main-branch merge, purchases, or load on unrelated/shared systems.
- Keep one authoritative execution state machine, tenant isolation, immutable evidence, provenance, partial success, watermarks, explicit approval, and durable acknowledgement.
- Preserve M2 raw evidence and its failed 100K/100 result; do not claim workflow capacity from spans.
- Keep unsupported capabilities visible as unsupported; require independent acceptance for production verdicts.

## Review Focus

- Duplicate/conflicting native span in an otherwise new batch must retain first-write-wins and exact partial-success/source counts; Task 2 tests both paths.
- An interrupted bulk transaction must leave no acknowledged partial trace and must recover on retry; Task 2 tests rollback/restart.
- A projection must not mistake new bulk telemetry for verified business outcome; Task 3 tests ingest-to-assurance.
- Studio must show missing permissions, incomplete evidence, stale projection, 429 and unsupported connector capabilities honestly; Task 4 tests these states.
- Long-run overload must expose unsent/timeouts and uncertain visibility; Task 5 retains the existing 100K evidence and tests lower-rate accounting.

---

### Task 1: Isolated backend convergence

**Files:** `agentfabric/studio/telemetry.py`, `.github/workflows/studio.yml`, `docs/product-convergence/INTEGRATION_STATUS.md`.

**Interfaces:** Consume M1 `b239110`, M2 `d341f32`, stacked M3 `f6a7654`, M4 `a2cb0f6`, evidence gaps `59a2c3f`; produce one schema-23 backend revision.

- [ ] Merge M2 into `codex/product-convergence-rc` from the #21 head and inspect every conflict.
- [ ] Run focused native telemetry, connector, intelligence, evidence-gap and migration suites on SQLite and disposable PostgreSQL.
- [ ] Record exact ancestry, schema, API and CI status; commit the integration checkpoint.

### Task 2: Persistence differential equivalence and recovery

**Files:** `studio_tests/test_native_bulk_equivalence.py`, `agentfabric/studio/telemetry.py` only if a reproduced defect requires it.

**Interfaces:** Compare the optimized PostgreSQL path with the prior per-span path using `telemetry.ingest`, canonical trace readback and `/verify`; retain identical external semantics.

- [ ] Write paired tests for new, duplicate, conflict, split, multi-trace, concurrent, incident-heavy and large exports, including provenance, sequence, partial success and tenant scope.
- [ ] Confirm the tests detect a forced mid-transaction interruption and successful retry after a disposable restart.
- [ ] Fix only reproduced semantic differences; rerun focused tests and commit.

### Task 3: Integrated backend journey and intelligence evaluation

**Files:** `studio_tests/test_converged_journey.py`, `docs/product-convergence/INTELLIGENCE_EVALUATION.md`, existing evaluation harness inputs/results.

**Interfaces:** Exercise connector exchange, native telemetry, explicit projection, evidence-gap plan approval and execution, assurance, and change impact through authenticated APIs.

- [ ] Run Claude's existing end-to-end demonstration and preserve its raw result.
- [ ] Add a PostgreSQL journey test that exercises M2's bulk path before projection and plan execution; assert observed, integrity, completeness and independent outcomes remain distinct.
- [ ] Run permitted frozen development/held-out evaluations and competent baselines; record abstention, mismatch and unsupported signal limitations.

### Task 4: M5 Studio authenticated customer journey

**Files:** separate Studio branch from `/home/ai/Documents/AgentFabric-MVP/agent-reliability-studio`; existing proxy, contract, client, route components and tests.

**Interfaces:** Generate against integrated `docs/openapi.json`; consume only authenticated same-origin `/api/af` endpoints listed in `docs/STUDIO_INTEGRATION_CONTRACT.md`.

- [ ] Pin the exact integrated backend revision, generate/check contract and extend proxy allowlist plus typed client for native telemetry, connectors, intelligence and plans.
- [ ] Build the connect → observe → investigate → diagnose → gap → approve → outcome → impact → correction → improvement journey within the existing design system.
- [ ] Test desktop/mobile, role denial, loading/error/empty/incomplete states, accessibility and unsupported-capability copy; run `bun run verify` and authenticated Playwright.
- [ ] Commit and publish a separate reviewable Studio PR.

### Task 5: Bounded integrated performance qualification

**Files:** `docs/product-convergence/INTEGRATED_PERFORMANCE.md`, checksummed raw outputs, reusable runner only where needed.

**Interfaces:** Preserve M2's historical trials; use a newly reserved exclusive host window and task-owned disposable services.

- [ ] Recalibrate the driver and profile sustained backlog/intermittent stalls without repeating settled M2 baseline experiments.
- [ ] Run lower-rate clean 100K and concurrent connector/projection/ingest/query trials with explicit limits, resource gates and exhaustive verification.
- [ ] Measure visibility under load, retained-history query, tenant skew, bursts, recovery and replica/hot-path experiments only within demonstrated host limits.
- [ ] Record p50–p99.9, maxima, offered/verified goodput, CPU/RAM/WAL/storage and any BLOCKED stages.

### Task 6: Release candidate package and verdicts

**Files:** `docs/product-convergence/RELEASE_MANIFEST.json`, capability matrix, onboarding/demo guide, backup/recovery/rollback guide, requirement-to-test matrix, `STATUS.md`.

**Interfaces:** Pin backend, Studio and preserved Go revisions; include hashes for all test evidence and package artifacts.

- [ ] Run applicable core, SQLite, PostgreSQL, SDK, Go Runner, migration/recovery and authenticated browser gates; investigate lease and migration-digest failures.
- [ ] Build a reproducible local release package without deployment; verify checksums and a clean install/demo.
- [ ] Publish reviewable integration PRs and provide separate local-demo, restricted-pilot and unrestricted-production verdicts with independent acceptance handoff.

## Self-review

The plan covers each requested subsystem with a checkable artifact and test gate. It intentionally keeps M3/M4 implementation ownership with Claude and avoids public deployment. Known resource or external integration limits are reported as BLOCKED with raw evidence rather than silently omitted.
