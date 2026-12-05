# AgentFabric integration checkpoint — 2026-12-04

**Historical checkpoint.** The finite V1 qualification completed on 2026-12-05; `FINAL_V1_QUALIFICATION.md` and root `STATUS.md` supersede this page's then-pending benchmark, browser and recovery instructions. The old status is retained to preserve the sequence of evidence.

## Exact source

| Layer | Verified input head | Integration state |
| --- | --- | --- |
| M1 native interoperability | `b239110b433051bafba026319ff5d03cb44edec9` | ancestor of evidence-gap branch |
| M2 performance | `d341f324a13eaa27d6ad7d914f9d61fe41eb8b25` | merged at `48e15c6a0caabbbf735bfa2feacc5b066a7dd48f` |
| M3 connectors | `f6a7654778e9fa27f4df4c15d774e8afa5094c31` | ancestor of evidence-gap branch |
| M4 intelligence | `a2cb0f6eb0c88c21ad6e52258643588d1343ba40` | ancestor of evidence-gap branch |
| Evidence gaps | `59a2c3f5c632678f14ade40f77ae0aedf4b26865` | integration branch starting point |

Isolated branch: `codex/product-convergence-rc`, based on PR #21. Migrations 17–23 remain intact. M2's set-based all-new single-trace persistence is present; M3/M4's API and schema contracts were not edited. The only overlapping changed file was `.github/workflows/studio.yml`, which merged automatically and retains the core, Studio, OpenAPI, demonstration and image gates while adding M2's pinned benchmark dependencies. Frozen release `ead77ac` and Go Runner `0d26eed8b58c5b6d949c8e00686e9576934dc3cd` were not modified.

## Verification at this checkpoint

- Focused integrated SQLite suites: 115/115 passed (native telemetry, incidents, migration, connectors, intelligence, evidence gaps).
- Existing authenticated end-to-end demonstration passed locally in 3.5 s. It stored 42 connector observations, used a genuine OpenTelemetry SDK capture, proposed and executed an approved read-only verification, distinguished a claimed success from the provider's `pending_review` state, and labelled change impact observational. Transcript is under `benchmarks/results/`.
- Four new paired differential tests passed on SQLite (the optimized SQL path was forced to execute): all-new, duplicates/conflicts, split and multi-trace, multi-source provenance, concurrent exports, 128 error spans, incident counts, watermark/integrity, tenant separation and a forced post-write transaction exception followed by an app restart and clean retry. A deliberately disabled bulk insert made the test fail, confirming sensitivity.
- One integrated SQLite test passed from M2 bulk native export through explicit M4 projection and M3 connector-bound evidence-gap planning, approval-gated read-only provider verification, assurance and immutable evidence. It confirms that observed success does not itself establish business authority.
- PostgreSQL differential equivalence, full integrated regression and Studio browser gates are pending in PR CI. No new performance load was run; M2's unfavorable 100K/100 trial remains authoritative historical evidence.

## Product convergence continuation

Backend PR #22: `codex/product-convergence-rc`, with a deterministic fix for the historical zero-quiescence clock-skew test at `ac5360b` and a migration source-snapshot/concurrent-write refusal at `7b2bf08`. Neither changed an API/schema contract. Python 3.11 and 3.12 Studio CI passed 524 SQLite and 524 PostgreSQL tests each at `7b2bf08`, including the new regressions. Studio PR #7: `codex/m5-integrated-studio` at `834bdc4`, consuming the merged OpenAPI through the authenticated proxy. Its native investigation, binding, approved read-only verification, connector authority, watermark pagination, bounded history verification, change impact and projection views passed `bun run verify` (78 endpoints, 136 schemas, 59 tests, typecheck, lint with six existing warnings, build). Go Runner remains at `ead77ac` and `make verify` passed locally. See `RELEASE_CANDIDATE.md`, `CAPABILITIES.md` and `ONBOARDING_AND_RECOVERY.md`.

The new exclusive host benchmark window is **not confirmed**. Keep the 100K and mixed-load campaign blocked until Claude's heavy work is confirmed stopped and preflight shows available resources. Preserve the old 100K/100 failure. Authenticated browser, physical crash recovery, held-out intelligence, competitive cost and independent acceptance gates remain open.

## Resume

Continue in `/home/ai/.codex/worktrees/agentfabric-product-convergence/AgentFabric`. Inspect `git status --short` and the branch HEAD before work. Do not change M3/M4 shared contracts without coordinating with Claude. The M2 benchmark host window is released; do not restart its task-owned database or run heavy integrated benchmarks until a new exclusive window is confirmed. Work on differential tests, Studio contract and release packaging independently meanwhile.
