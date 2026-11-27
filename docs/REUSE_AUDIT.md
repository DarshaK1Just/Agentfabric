# Reuse Audit

Audited 2026-11-27 using GitHub repository metadata plus shallow, read-only
clones at the commits below. No source, tests, datasets, or assets were copied
into AgentFabric.

## License decision

No `LICENSE*`, `COPYING*`, or `NOTICE*` file was detected at depth two in any
of the six audited repositories. Until an owner supplies a verified compatible
license, all are **reference-only**. This restriction overrides technical
usefulness.

| Repository | Commit inspected | Evidence observed | Classification | Clean-room treatment |
| --- | --- | --- | --- | --- |
| `agent-autopilot` | `0f42ae3ff83afb5cc411ca4c4d62ee2eeb08164b` | SQLite WAL store, atomic ingest cursor/aggregate transactions, audit table, crash and determinism scripts, 3 test files | ADAPT | Recreate only the general invariants in S01/S02: durable intent before effect, atomic progress with derived state, audit records; do not copy schema/code. |
| `agentic-rca` | `c3354a790e00549c3a1b5d07c1d5d5fbf60f6242` | DuckDB deterministic structured retrieval, tenant/time filtering, 5 test files, optional LLM path | ADAPT | Use as design evidence for evidence-first RCA workloads in S05; independently design schemas and fixtures. |
| `multi-agent-claims-pipeline-plum` | `8132eea6ea914a53b6ce58955f6f5d5499eaae1b` | Fixed-order supervisor, decision trace persistence, SQLite store, 4 test files | ADAPT | Retain the idea of deterministic policy routing and traceable decisions; reimplement policy model and persistence semantics. |
| `self-improving-ai-agent` | `c7f8ad72849170f5848611460c998f4c644962be` | JSON memory, evaluator and rule-based learning loop, one test module | REIMPLEMENT | S04 needs versioned evaluation, datasets, safety gates, and causal attribution beyond this prototype. |
| `dynamo-log-report-fixed` | `df9ec33c0f101e7d0d32487204933ce61ba22ba1` | Exact artifact verifier, task manifest, two test files | ADAPT | Use the methodology: deterministic fixture + exact verifier + explicit timeout; write new AgentFabric benchmarks. |
| `quantforge-hft-platform` | `91b33fa8894bd21d8bcaf909de1ce1051df44fc9` | Redis-stream event bus, retry/DLQ intent, event schemas, mixed Python/TypeScript services, no detected tests | EXCLUDE | Its domain integrations and incomplete recovery implementation are out of S00 scope; only review its reliability lessons in future ADRs. |

## Findings and gaps

- No audited repository supplies the complete AgentFabric kernel: deterministic
  replay, leased distribution, sandboxed tools, governed policies, and
  executable research evaluation must be designed as one coherent system.
- `agent-autopilot` is the most directly relevant reliability reference, but
  SQLite is not itself the S02 distributed persistence decision.
- `quantforge-hft-platform` documents retry paths, but code inspection shows
  recovery-related TODOs; it is not evidence that recovery is implemented.
- Dependency manifests range from loose minimum versions to old pins; none is
  adopted by S00.
