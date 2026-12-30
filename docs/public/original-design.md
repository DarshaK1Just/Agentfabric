> The README as it was before December 2026: the S01 design narrative and later notes. Kept for history. The current overview is the [README](../../README.md).

# AgentFabric current product

This repository contains the integrated AgentFabric backend: durable authoritative execution, native OTLP observation, connector evidence, investigation, read-only verification and release assurance. The Studio frontend is maintained in the separate [Agent Reliability Studio repository](https://github.com/DarshaK1Just/agent-reliability-studio). The Go Runner is a separate source project; its assembly and source revisions are recorded in [FINAL_PRODUCT_STATUS.md](../consolidation/FINAL_PRODUCT_STATUS.md).

The original S01 design narrative below is preserved as historical research and does **not** describe the current API or installation. For current setup, capabilities, recovery and test evidence, use [onboarding and recovery](../product-convergence/ONBOARDING_AND_RECOVERY.md), [capabilities](../product-convergence/CAPABILITIES.md), [final qualification](../product-convergence/FINAL_V1_QUALIFICATION.md) and [consolidation status](../consolidation/FINAL_PRODUCT_STATUS.md). The sustained 100K/40 performance gate and independent acceptance remain unresolved. The unqualified storage correction is retained in archive, not active runtime.

---

<div align="center">

<h1>AgentFabric</h1>

<p><strong>Durable agent runtime &amp; adaptive execution infrastructure</strong></p>
<p>Stateful execution. Governed actions. Reproducible intelligence.</p>

<img alt="Project status: development" src="https://img.shields.io/badge/status-in%20development-2563eb?style=flat-square">
<img alt="Design: event sourced" src="https://img.shields.io/badge/design-event%20sourced-0f766e?style=flat-square">
<img alt="Target language: Python" src="https://img.shields.io/badge/target-Python%203.11%2B-3776ab?style=flat-square">

[Run locally](#development-status) · [Architecture](#architecture) · [Execution semantics](#execution-semantics) · [S01 contract](../public/s01-runtime.md) · [Audit](../reports/s01-audit.md) · [Roadmap](../public/roadmap.md)

</div>

> **Development preview.** AgentFabric is an independent systems-engineering and applied AI research project. This branch includes a Python/SQLite **S01 local reference runtime**, executable tests and a real process-crash recovery demo. The architecture below also describes later stages: distributed execution, governed provider integration, adaptive policies and benchmark targets remain planned. See the [S01 operating contract](../public/s01-runtime.md) and [audit](../reports/s01-audit.md) for implemented behavior, evidence and limits.

## Why AgentFabric?

As agents move from single-turn assistance to long-running work, the unit of reliability is no longer a model response. It is the entire execution: the definition that was authorized, the state that survived a failure, the tools that changed the environment, and the evidence that the task actually succeeded.

AgentFabric investigates a runtime that makes those properties explicit. The model proposes actions; deterministic infrastructure controls their execution, persistence and recovery. An independent evaluation plane measures behavior and tests candidate policies before they can influence subsequent runs.

The project targets three coupled problems:

| Problem | Engineering direction |
| :--- | :--- |
| **Durable execution** | Event-sourced state, immutable run identity, transactional transitions, checkpoint validation and replay |
| **Governed autonomy** | Fenced task ownership, scoped tool capabilities, durable effect intent, isolated environments and fail-closed recovery |
| **Measurable intelligence** | Executable outcome verifiers, trace attribution, held-out environments and budget-aware policy selection |

## Architecture

<p align="center"><img src="../diagrams/architecture-overview.png" width="100%" alt="AgentFabric conceptual architecture: control plane, durable runtime, distributed workers, model and tool execution, durable storage, evaluation and governance"></p>

*Figure 1. Target architecture. The illustration includes planned subsystems; arrows summarize responsibilities, not an implementation-level protocol. See the [execution contracts](../public/architecture.md) for the authoritative design.*

| Subsystem | Responsibility |
| :--- | :--- |
| Control plane | Validate requests, bind workflow definition and input identity, expose progress and operator controls |
| Execution kernel | Apply legal state transitions, persist ordered facts, restore checkpoints, replay recorded outcomes |
| Scheduler and workers | Atomically claim eligible work; maintain leases and fencing epochs; apply fairness, retry budgets and backpressure |
| Model and tool gateway | Normalize provider interfaces, validate tool arguments, authorize capabilities, enforce execution and resource boundaries |
| Persistence | Start with SQLite for local correctness; introduce PostgreSQL for multi-worker transactional execution |
| Evaluation plane | Run isolated trials, grade environment outcomes, attribute failures and compare candidate policies |
| Operations | Structured telemetry, reproducible builds, security review, profiling and deployment tooling |

The runtime starts small: local correctness must be demonstrated before distribution, and a shared transactional store must be measured before introducing additional queue or cache infrastructure.

## Execution semantics

```mermaid
flowchart LR
    A[Submit] --> B{Identity check}
    B -->|Identical retry| C[Return existing run]
    B -->|Conflicting request| D[Reject]
    B -->|New run| E[Commit definition and input]
    E --> F[Claim eligible step]
    F --> G[Validate policy and execute]
    G --> H[Commit outcome and transition]
    H --> I{More work?}
    I -->|Yes| F
    I -->|No| J[Terminal outcome]
    G -->|Ambiguous effect| K[Reconcile or suspend]
    K -->|Confirmed outcome| H
```

### Correctness contracts

| Invariant | Required behavior |
| :--- | :--- |
| Definition authority | Execute the committed version, never a conflicting caller-supplied definition. |
| Idempotent admission | Identical requests reuse a run; conflicting identity, input or definition is rejected. |
| Atomic state | A legal transition and its journal record become durable together. |
| Replay equivalence | Validated checkpoint plus suffix reconstructs the same state as full-history replay without repeating recorded calls. |
| Fenced ownership | Superseded worker epochs cannot commit task results. |
| Effect safety | Persist intent before dispatch; reconcile unresolved outcomes or fail closed. |
| Policy isolation | Model or tool output cannot override authorization, budget or sandbox rules. |

### Recovery is not blind retry

```mermaid
sequenceDiagram
    participant R as Runtime
    participant D as Durable store
    participant W as Worker
    participant P as External provider
    R->>D: Commit workflow identity
    W->>D: Claim task and load committed definition
    D-->>W: Lease epoch and durable state
    W->>D: Persist effect intent and stable identity
    D-->>W: Commit acknowledged
    W->>P: Dispatch with stable key if supported
    Note over W,P: Failure before durable outcome
    R->>D: Recover journal and pending intent
    alt Reliable provider reconciliation available
        R->>P: Resolve effect identity
        P-->>R: Confirmed outcome
        R->>D: Commit confirmed result with valid ownership
    else Outcome remains ambiguous
        R->>D: Mark uncertain and suspend unsafe redispatch
    end
```

An external system may complete an operation even if the worker loses its response. Fencing rejects stale database writes; it cannot retract a remote call already dispatched. AgentFabric does not assume exactly-once effects across arbitrary providers. The [failure matrix and trust boundaries](../public/architecture.md) define when retries are safe and when human or provider reconciliation is required.

## Evaluation and adaptive execution

The research objective is to improve **cost per verified successful task**, not simply reduce token counts or increase the number of autonomous steps.

```mermaid
flowchart LR
    A[Versioned task environments] --> B[Isolated trials]
    C[Fixed baseline policy] --> B
    D[Candidate adaptive policy] --> B
    B --> E[Executable outcome verifiers]
    E --> F[Quality, reliability, latency, cost]
    F --> G{Held-out acceptance gate}
    G -->|Pass| H[Versioned policy promotion]
    G -->|Fail| I[Retain baseline and analyze failure]
```

Candidate policies may adapt model routing, context selection, tool choice, retry limits and stopping conditions within hard safety constraints. Experiments will separate model behavior, tool failure, orchestration defects and environment failures. Policy versions, model versions and verifier versions remain part of the experimental record. Reinforcement learning or learned policy optimization is an experimental direction, not an implemented claim or prerequisite for the initial runtime.

## Benchmark objectives

| Metric | Target | Evidence required |
| :--- | :--- | :--- |
| In-flight simulated workflows | **1,000+** | Overlapping runs, multiple workers, defined fault injection |
| Cost per verified successful task | **25% lower** | Paired fixed-policy baseline, held-out quality gate |
| Duplicate external effects | **0 observed** | Independent fake-provider ledger under specified failures |
| Stale-worker commits | **0 observed** | Lease expiry, reassignment and delayed completion probes |
| Replay equivalence | All defined cases | Full replay versus validated historical checkpoint and suffix |
| Runtime performance | Measured p50/p95/p99 and throughput | Repeatable load shapes, durability settings and hardware |
| Recovery and isolation | Measured recovery latency; no observed isolation breach in defined suite | Real process failures and adversarial authorization probes |

**Targets, not results.** Synthetic workflow throughput is not live LLM throughput. Every public result must identify the tested commit, hardware, workload, seed, dependency lock, baseline, fault model, raw observations and limitations. Cost includes unsuccessful attempts; uncertain outcomes do not count as successes.

See the [benchmark and evaluation protocol](../public/benchmarks.md) for experiment design and acceptance evidence.

## Reference workloads

| Workload | Verifiable outcome |
| :--- | :--- |
| Software engineering | Tests pass in isolated repositories without regressing existing behavior; corrections remain bounded. |
| Incident investigation | Evidence-linked hypotheses, controlled fault scenarios and reproducible diagnostic outcomes. |
| Financial decision workflows | Synthetic requests, deterministic policy checks, auditable decisions and explicit effect reconciliation. |

These workloads exercise the same runtime contracts without requiring private customer data, employer code or restricted assessment assets.

## Development status

The S01 backend supports immutable versioned sequential definitions, idempotent admission, a transactional journal/state projection, deterministic replay, historical checkpoint validation, explicit uncertain-effect resolution and cancellation between dispatches. One local runtime owns a database at a time; trusted adapters execute outside database transactions. There are no runtime third-party dependencies or paid API requirements.

Run from a Linux/POSIX checkout with Python 3.11+:

```bash
python -m unittest discover -s tests -v
python -m examples.durable_demo
python -m agentfabric --help

# Equivalent convenience targets, plus a local synthetic benchmark:
make verify
make demo
make benchmark
```

The demo kills a subprocess after a separate fake-provider ledger commits an effect, recovers the run as uncertain, reconciles the durable receipt, and finishes without a second physical effect. Replay invokes no adapters. The provider ledger deliberately does not deduplicate calls, so it cannot hide an unsafe redispatch.

**Scope:** local disk, synchronous sequential execution and trusted Python adapters. No distributed workers, tenant security, sandbox, HTTP service or live model integration. Checkpoint replay validates the full historical prefix and makes no acceleration claim. The local benchmark measures sequential synthetic execution; it does not establish the 1,000-in-flight or cost-reduction objectives above.

### Milestones

| Stage | Scope | Acceptance focus |
| :--- | :--- | :--- |
| S00 | Engineering foundation | Reproducible environment and architecture review |
| S01 | Deterministic local runtime | Legal transitions, identity, effect boundaries and crash recovery |
| S02 | Distributed execution | Real concurrent workers, transactional claims, lease expiry and fencing |
| S03 | Governed model and tool execution | Capability enforcement, isolation and bounded resource use |
| S04 | Evaluations and adaptive policies | Held-out experiments, executable verification and attribution |
| S05 | Reference workloads | End-to-end domain correctness and provenance |
| S06 | Performance and chaos engineering | Load curves, tail latency, recovery and fault evidence |
| S07 | APIs, SDK, observability and deployment | Reproducible operational demo and CI |
| S08 | Research and release | Independent reproduction, security and licensing review |

A milestone advances only on evidence tied to the tested revision. A passing test count alone does not establish correctness. See the [full roadmap](../public/roadmap.md).

## Repository guide

| Document | Contents |
| :--- | :--- |
| [S01 runtime](../public/s01-runtime.md) | Working Python API, data contracts, recovery, cancellation, ownership and limitations |
| [Backend audit](../reports/s01-audit.md) | Baseline evidence, failure modes, research decisions and next backend gate |
| [S01 acceptance](../reports/s01-acceptance.md) | Independent review, tested source SHA, original logs, crash-demo result and raw local benchmark samples |
| [Architecture](../public/architecture.md) | Execution contracts, failure model, scheduling, trust boundaries and diagrams |
| [Benchmarks](../public/benchmarks.md) | Reliability, scalability, cost and held-out evaluation protocols |
| [Research](../public/research.md) | Public engineering requirements, published research and resulting design decisions |
| [Roadmap](../public/roadmap.md) | S00–S08 implementation sequence and executable acceptance gates |
| [Diagram assets](../diagrams/) | Conceptual architecture, lifecycle and recovery illustrations |

## Research foundations

AgentFabric draws on [Temporal](https://github.com/temporalio/temporal), [Beldi (OSDI 2020)](https://www.usenix.org/conference/osdi20/presentation/zhang-haoran), [OpenAI's harness engineering research](https://openai.com/index/harness-engineering/), [Anthropic's agent evaluation methodology](https://www.anthropic.com/research/demystifying-evals-for-ai-agents), [PostgreSQL](https://www.postgresql.org/docs/) and [MCP](https://modelcontextprotocol.io/). See the [research notes](../public/research.md) for the relationship between each source and our design.

Independent engineering project. References do not imply affiliation, inherited performance guarantees or a claim to replace mature workflow engines. Source-release and licensing terms remain subject to review.

### S03 local capability example

Run `python3 -m examples.governed_demo` from the checkout. Schema-v2
workflows use the trusted host's `LocalCapabilities` registry. The host
chooses the run namespace as principal. A grant must match that namespace,
tool name and version exactly. Each adapter also binds the declared step
kind. Missing grants, explicit denies, unavailable bindings and invalid
arguments fail the run before a dispatch intent. Duplicate policy keys
invalidate the configuration. Schema-v1 workflows use the legacy registry.
Use a capabilities-only Runtime for a governed workload.

Pure adapters receive the declared argument object. Governed effect adapters use
`handler(args, *, effect_key)`. The runtime supplies the immutable key from
the committed effect intent, and reserves that argument name in effect schemas.
An adapter should use the key to deduplicate its business operation. If it
raises after dispatch, the journal records only `AdapterError` and the effect
becomes uncertain. Replay and restart leave dispatch suspended until an operator
reconciles the outcome. An explicit `not_applied` resolution permits a retry
with the same key. Pure adapter exceptions also record `AdapterError` and fail
the run. Public arguments and successful results remain visible in the journal.

For the adapter argument schema, all fields are required,
additional fields are rejected, and supported types are string, integer and
boolean. The argument object is limited to 4,096 canonical JSON bytes.
Durable start and rejection events refer to the committed step ID. A
rejection records zero new attempts and excludes argument values. The S01
journal still stores workflow data and results, so supply public values only.

Handlers execute as trusted Python in the runtime process. The per-call
max_steps limit and cancellation operate between dispatches. Host principal
authentication, OS-level isolation and hard resource limits,
and integration with S02 remain future work.

A next isolation slice could run one fixed, packaged pure adapter under a
separate Linux identity with a read-only filesystem, no inherited secrets or
host descriptors, denied network access, syscall restrictions, and enforced
CPU, memory, wall-time and output limits. Acceptance should exercise those
controls with benign fixtures and verify cleanup and fail-closed startup on
hosts missing a required control. Current capability checks rely on trusted
in-process adapters and the host's choice of principal.

### Trusted local MCP stdio

The host calls `caps.register_stdio(name, version, kind, schema, argv=...,
peer_tool=..., timeout=5)` and passes the capabilities to `Runtime`.
Use an absolute executable and fixed arguments. The host binds the peer's
tool name at registration. The workflow supplies validated public arguments.
Run `python3 -m unittest tests.test_mcp -v` to exercise the fixture from
submission through durable recovery.

Each permitted call launches one trusted Linux peer with an empty environment,
a working directory of `/`, and pipes for newline-delimited UTF-8 JSON-RPC.
The client pins MCP 2025-06-18, requires the tools capability, sends
`notifications/initialized`, and issues one `tools/call`. Its supported
result is a list of text content blocks. The returned object contains only
`content`. Rejected responses include protocol errors, tool errors, unknown
response IDs, unsupported content, and unsolicited messages. This profile
supports fixed bindings without discovery or server-initiated requests.
See the [MCP lifecycle](https://modelcontextprotocol.io/specification/2025-06-18/basic/lifecycle),
[stdio transport](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports),
and [tool calls](https://modelcontextprotocol.io/specification/2025-06-18/server/tools).

Stdout and stderr each have a cumulative 65,536-byte limit, including
shutdown. A single deadline covers the exchange and exit. Shutdown requires Linux pidfd support, default SIGCHLD handling, and sole
wait ownership of the peer. On normal exit the supervisor observes the leader
without reaping it, signals the original process group to terminate remaining
helpers, then reaps the leader. Failure and exception cleanup use the same
signal-before-reap order. This covers cooperating helpers in that group.
Processes that leave it require a stronger external containment boundary. Diagnostics are discarded. An
interrupted effect remains uncertain and carries its runtime-generated key in
`params._meta["agentfabric.local/effectKey"]` for a cooperating provider.
No credentials are required by the fixture. The peer has the host user's
filesystem and network privileges. Only operator-reviewed executables and
arguments qualify for this profile. Untrusted execution remains unsupported.

## Studio control plane (optional)

`agentfabric.studio` adds a workspace-scoped HTTP control plane, a durable-job worker, four native
fault-injected workloads, independent verification and evidence export on top of the unchanged
standard-library runtime. See [docs/studio/architecture.md](../studio/architecture.md).

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements-studio.lock
make verify        # core runtime tests: standard library only, no installs
make studio-test   # Studio tests; every optional dependency is REQUIRED here (missing => failure, not skip)
make openapi                                              # regenerate docs/openapi.json
```
