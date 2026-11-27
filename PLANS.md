# AgentFabric Staged Plan

| Stage | Scope | Entry gate | Exit gate |
| --- | --- | --- | --- |
| S00 | Engineering foundation | Empty repository | Reproducible Python toolchain, offline checks, context and audit evidence |
| S01 | Deterministic runtime and replay | S00 PASS | Canonical event model, replay equivalence tests, deterministic clock/IDs |
| S02 | Scheduling, persistence, leases, recovery | S01 PASS | Lease fencing, checkpoint recovery, multi-worker fault tests |
| S03 | Models, MCP, isolated tools | S02 PASS | Capability policy, sandbox boundary, tool trace and containment tests |
| S04 | Evaluation and adaptive policies | S03 PASS | Versioned evaluation datasets, reproducible scores, policy guardrails |
| S05 | RCA and financial workloads | S04 PASS | Deterministic workload harnesses and decision provenance |
| S06 | Performance, concurrency, chaos | S05 PASS | Load, contention, partition, and crash evidence |
| S07 | Observability, APIs, deployment | S06 PASS | Trace/metric contracts, API compatibility, operational runbooks |
| S08 | Research/open-source readiness | S07 PASS | Reproducibility package, licensing, threat review, release checklist |

Each stage remains blocked until its gate has current, recorded evidence. No
later-stage feature is implemented merely because its interface is anticipated.
