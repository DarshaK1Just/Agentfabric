# Status: AgentFabric backend, Claude track (M1, M3, M4)

Updated at the handoff to Codex (M2 owner). Frozen release `ead77ac` is unchanged. Nothing here is independently reviewed.

| Milestone | State | Revision |
|---|---|---|
| M1 native interoperability correctness | implemented; PR #17; CI green (both workflows) per Codex | `b239110b433051bafba026319ff5d03cb44edec9` |
| M3 connector foundation | implemented; separate PR | `4ce9603` |
| M4 evidence model and diagnosis slices | implemented; separate PR | PR head |
| Evidence-gap / verification planning | interface defined only | none |
| Next evaluation (RCAEval, calibrated abstention) | contract written; **not run** | `docs/intelligence-evaluation-contract.md` |

**Local verification on the M4 tree (includes M3), before the final docs-only commits:** studio suite SQLite 457 OK, PostgreSQL 16 457 OK
(`AGENTFABRIC_REQUIRE_FULL=1`, no skips), core 156 OK. An earlier run failed (PostgreSQL ambiguous upsert columns, integer flags in
`CASE WHEN`, stale migration-count tests, OpenAPI drift); all fixed and re-run. CI for the M3/M4 PRs was not yet read at writing time.

**Measured and preserved:** held-out Lab evaluation (synthetic): root-cause service top-1 100% **equal to a trivial first-error baseline,
not an advantage**; failure-category top-1 about 64.5%; telemetry-invisible conditions (false success, partial commit, stale data,
duplicate delivery) 0% from telemetry alone; mismatch precision/recall 1.0 only when a read-only provider is bound (measures read-back
mechanics). The first held-out run was 429-contaminated and is INVALID (`benchmarks/results/INVALID_429_contaminated.md`; raw files lost).

**Not done / blockers:** logs and metrics ingestion; RCAEval and other external datasets (one RCAEval case downloaded, licence unchecked);
OAuth, mTLS, streams, batch import, custom adapters, live MCP/A2A; L4/L5 grants unbound; the six-query-per-span ingest path untouched
(Codex M2); AF-A01..A06 BLOCKED pending the original acceptance kit; no real Stripe/S3/GitHub Actions; no independent review; no
production-readiness or competitive claim.
