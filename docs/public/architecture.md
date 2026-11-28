# Architecture and execution contracts

**Status:** Target platform design. This branch implements the bounded local S01 subset documented in [S01 runtime](s01-runtime.md); distributed scheduling and governance below remain requirements for later stages. See the [audit](../reports/s01-audit.md) for the implementation/evidence boundary.

[Back to README](../../README.md)

## Design boundaries

AgentFabric separates execution authority, external effects and evaluation. A model can request an action but cannot grant itself permission to execute it. Persistence owns committed facts; a worker operates against a committed workflow version; an evaluator measures the outcome and cannot rewrite a historical run.

The first backend is deliberately local and transactional. PostgreSQL is introduced only after the deterministic kernel and its failure semantics pass independent validation. Redis, Kafka and other infrastructure are options to evaluate after contention, queue depth and resource measurements, not baseline requirements.

## Execution invariants

| Contract | Required semantics |
| --- | --- |
| Immutable identity | Scope run identity appropriately; bind it to normalized input and committed definition/version. Reject conflicts before provider dispatch. |
| Legal transitions | Validate predecessor state and transition; terminal states are not silently reopened. |
| Atomicity | Journal event, state transition and associated durable scheduling changes commit together where they share a transaction. |
| Ordered history | Assign monotonic per-run event sequence numbers; reject conflicting versions. Use a safe scalar sequence mechanism rather than scanning all history on every append. |
| Replay | Reconstruct recorded outcomes without fresh model or tool calls. Validate checkpoint state against its historical prefix before applying the suffix. |
| Intent | Persist a stable logical effect identity and request metadata before invoking any effectful provider. |
| Ownership | Under S02, task claims establish an expiring lease with increasing fencing epoch. Conditional heartbeat and result writes check the current owner, epoch and expiration policy. |
| Cancellation | Prevent new dispatch after committed cancellation; record/reconcile actions that may already be in flight. |
| Authorization | Capability, tenant, identity, argument schema and budget checks occur at the execution boundary. |

### Lifecycle

> **Illustrative asset:** The graphic below includes proposed S02 scheduling and governance. Its generic guarantee labels are design goals. In particular, external-effect intent must be persisted **before** any external dispatch, not deferred to the final checkpoint, and fenced ownership does not prohibit all duplicate physical execution.

![Conceptual workflow lifecycle](../diagrams/workflow-lifecycle.png)

The authoritative sequence is admit → commit identity → claim eligible work → authorize → persist effect intent when required → dispatch → commit recorded outcome with valid ownership → advance or terminate.

## External-effect recovery

Runtime persistence and an arbitrary external service do not share an atomic transaction. A worker can crash between dispatch and durable outcome persistence, leaving a pending intent whose true remote status is unknown.

1. Derive effect identity from the logical operation and run identity, not the current worker attempt.
2. Persist intent before dispatch, including sufficient metadata to detect request conflicts.
3. Use provider idempotency only if its documented scope, retention and behavior cover the operation.
4. Commit confirmed results and the associated transition with the required fencing check.
5. Recover from durable history. Reuse recorded results. Reconcile pending effects through reliable evidence or a verified provider contract.
6. If the provider outcome cannot be established, mark the operation uncertain and block unsafe redispatch. Escalation is not success.

> **Illustrative asset:** The original recovery illustration assumes an idempotent provider. Its “no duplicate external effect” label is conditional on the specified provider contract and observed fault-test results; it is not an unconditional system guarantee. Use the protocol above and the README sequence diagram as the authoritative semantics.

![Conceptual external-effect recovery sequence](../diagrams/effect-recovery.png)

### Fault matrix

| Fault | Acceptance condition |
| --- | --- |
| Crash before admission commit | No partial run; identical resubmission safe |
| Conflicting caller workflow definition | Reject before dispatch, or use the committed definition under an explicit compatible API contract |
| Duplicate identity with changed input | Explicit rejection; no new effect |
| Crash before effect intent persistence | No dispatch without durable intent; recover eligible work |
| Crash after intent persistence, before or during dispatch | Pending intent remains visible; do not retry an ambiguous operation without proven safety |
| Provider succeeds but response is lost | No blind redispatch; confirm outcome or mark uncertain |
| Crash during uncertain-state persistence | Recover a legal committed state; no unsafe redispatch |
| Crash after outcome commit | Replay outcome without invoking provider again |
| Invalid historical checkpoint | Detect mismatch; recover only from verified history or fail closed |
| Worker lease expiry | Stale result write rejected; outstanding external action may require reconciliation |
| Cancellation racing dispatch | Observe committed authorization boundary; account for any in-flight effect |
| Database outage / overload | Bounded retry, backpressure and explicit state; no silent data loss |

## Distributed scheduler (S02)

The proposed initial distributed backend uses PostgreSQL as the durable queue and state authority. Claims use short transactions and row-level concurrency control; ownership changes advance a monotonic epoch. Expiry is based on the database time contract, not independently drifting worker clocks. Model and tool calls execute outside database transactions. Completion commits verify ownership and update the event journal and task state atomically.

A transactional outbox may be used when state changes must emit messages. Delivery can be at least once: consumers still need deduplication. Distinguish leases, fencing, idempotency and reconciliation; none of them substitutes for all the others.

Test real concurrent worker processes, contention, lost heartbeats, expired ownership, delayed commits, process kill, deadlocks, retry starvation, fairness and recovery. Document the consistency/isolation level and operational assumptions.

## Governed execution (S03)

Trust boundary: user input, retrieved content, tool responses and model outputs are untrusted. Each action is checked against a versioned capability policy. Design for scoped credentials, allowlisted capabilities, schema validation, resource budgets and auditable decisions. Sandbox workloads require ephemeral workspaces, explicit network access and CPU, memory, wall-time and storage constraints. Ordinary containers are not automatically equivalent to hardened VM isolation; record the actual threat model and residual risks.

Persist only the trace data needed for diagnosis and reproducibility. Redact credentials and sensitive tool payloads; define retention and tenant isolation. Provider abstraction and MCP interoperability do not confer authorization by themselves.

## Evaluation plane (S04)

A versioned trial contains task, environment, model, policy, verifier and budget identities. Each trial produces observable execution traces and a verified outcome. The adaptive policy can choose routes, context and bounded actions only inside the hard execution contract. It cannot alter safety rules or retrospectively modify facts.

Evaluation environments are isolated from live external systems. Use held-out tasks, paired comparisons, multiple seeds, verifiers and failure attribution before any policy promotion. An unvalidated candidate does not become a default simply because it is cheaper.

## Engineering decisions and non-goals

- Modular local execution core before distributed deployment.
- Transactional ownership and state before additional messaging systems.
- Provider-independent interfaces and deterministic fake adapters before live API experiments.
- Explicit uncertain outcomes rather than unconditional exactly-once claims.
- No production scale, security certification or availability claims without measured evidence.
- Original implementation; prior restricted work remains excluded unless reuse rights are established.
