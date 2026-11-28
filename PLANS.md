# AgentFabric Staged Plan

| Stage | Scope | Entry gate | Exit gate |
| --- | --- | --- | --- |
| S00 | Engineering foundation | Empty repository | Reproducible Python toolchain, offline checks, context and audit evidence |
| S01 | Deterministic runtime and replay | S00 PASS | Canonical event model, replay equivalence tests, deterministic clock/IDs, crash/restart evidence |
| S02 | Scheduling, persistence, leases, recovery | S01 independently accepted | Lease fencing, checkpoint recovery, multi-worker fault tests |
| S03 | Models, MCP, isolated tools | S02 PASS | Capability policy, sandbox boundary, tool trace and containment tests |
| S04 | Evaluation and adaptive policies | S03 PASS | Versioned evaluation datasets, reproducible scores, policy guardrails |
| S05 | RCA and financial workloads | S04 PASS | Deterministic workload harnesses and decision provenance |
| S06 | Performance, concurrency, chaos | S05 PASS | Load, contention, partition, and crash evidence |
| S07 | Observability, APIs, deployment | S06 PASS | Trace/metric contracts, API compatibility, operational runbooks |
| S08 | Research/open-source readiness | S07 PASS | Reproducibility package, licensing, threat review, release checklist |

Each stage remains blocked until its gate has current, recorded evidence. No
later-stage feature is implemented merely because its interface is anticipated.

## S02 recommendation

S02 should preserve the S01 journal contract while adding a PostgreSQL-backed
adapter, partitioned scheduling, worker ownership leases, monotonically
validated fencing tokens at effect boundaries, idempotent outbox/reconciliation
workflows, and multi-process fault tests. Its acceptance gate must prove that a
stale lease holder cannot commit an effect after a newer fence, that recovery is
safe through worker death and database restart, and that duplicate deliveries
do not produce a second durable result.
