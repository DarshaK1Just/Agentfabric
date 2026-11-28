# Research foundations and engineering direction

**Reference snapshot:** 28 November 2026. Representative public engineering roles, systems publications and product documentation. This is a targeted synthesis, not an exhaustive hiring-market survey or a prediction of any company's private plans.

[Back to README](../../README.md)

## From public signals to implementation requirements

| Public reference | Technical signal | AgentFabric requirement |
| --- | --- | --- |
| [OpenAI: Agent Runtime infrastructure role](https://openai.com/careers/software-engineer-product-infrastructure-agent-runtime-san-francisco/) | Persistent agents need asynchronous progress, shared execution primitives and recovery. | Durable workflow identity, explicit state, asynchronous scheduling and observability. |
| [OpenAI: AI Systems Engineer, Codex Agents](https://openai.com/careers/ai-systems-engineer-codex-agents-san-francisco/) | Agent harnesses connect model behavior, environments, performance and evaluation. | Provider-neutral execution boundaries, sandboxing, failure attribution and controlled policy ablations. |
| [OpenAI: Harness engineering, February 2026](https://openai.com/index/harness-engineering/) | Machine-checkable repository constraints and legible environments support reliable agent-led development. | Versioned architecture, acceptance gates, isolated testing and reproducible diagnostics. |
| [Anthropic: Effective harnesses for long-running agents, November 2025](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents) | Work across context windows requires durable progress artifacts and incremental execution. | Explicit checkpoints, versioned task progress and restart-safe state. |
| [Anthropic: Scaling Managed Agents, April 2026](https://www.anthropic.com/research/managed-agents) | Separating orchestration/model control from action execution makes the harness more adaptable. | Stable interfaces between runtime, provider adapters and execution environments. |
| [Anthropic: Demystifying evals for AI agents, January 2026](https://www.anthropic.com/research/demystifying-evals-for-ai-agents) | Agent evaluation must grade environment outcomes over multiple trials. | Executable verifiers, held-out tasks, trace analysis and regression suites. |
| [AWS: Bedrock AgentCore isolated sessions](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html) | Stateful session execution and compute isolation are distinct from durable application state. | Explicit session lifecycle, resource limits, isolation boundaries and external durable storage. |
| [Microsoft: Agent Framework workflow concepts](https://learn.microsoft.com/en-us/agent-framework/concepts/workflows/) | Inspectable workflow paths coordinate code, agents, checkpoints and approvals. | Typed execution contracts, explicit state and operator approval boundaries. |

The common direction is an increasingly sophisticated system around the model: persistent execution, reliable actions, trustworthy environments, instrumentation and measurable feedback. AgentFabric investigates these capabilities as an independent implementation rather than claiming to replicate proprietary architectures.

## Foundational systems and methods

| Reference | Relevance |
| --- | --- |
| [Temporal](https://github.com/temporalio/temporal) | Durable workflow execution and history-driven recovery; informs replay and failure semantics. |
| [Beldi: Fault-tolerant and transactional stateful serverless workflows, OSDI 2020](https://www.usenix.org/conference/osdi20/presentation/zhang-haoran) | Log-based fault tolerance and transactional serverless composition; motivates explicit persistence and effect boundaries. Its reported evaluation across 1,000 Lambda functions is a different workload, not evidence for AgentFabric's concurrency target. |
| [LangGraph](https://github.com/langchain-ai/langgraph) | Stateful agent graphs, persistence and human intervention; informs the distinction between agent composition and execution infrastructure. |
| [OpenAI Codex](https://github.com/openai/codex) | Agent harness, tools and execution environments. |
| [PostgreSQL documentation](https://www.postgresql.org/docs/) | Transactions, isolation, locks and concurrency control. |
| [Model Context Protocol](https://modelcontextprotocol.io/) | Interoperable tools and resources; not a replacement for authorization. |
| [OpenTelemetry](https://opentelemetry.io/) | Trace and metric interoperability. |

## Design decisions derived from the research

1. Prove a minimal deterministic kernel before adding distributed scheduling.
2. Treat immutable identity, persisted outcomes and effect intent as execution invariants.
3. Separate the model, orchestration logic and action environment through explicit contracts.
4. Use hard authorization and resource limits outside the model's control.
5. Measure real outcome quality and cost, not transcript plausibility or token count alone.
6. Compare policies in controlled, held-out environments; do not promote unvalidated adaptation.
7. Record errors and limitations with results. Keep the engineering lifecycle independently reproducible.

The documentation follows the pattern of mature infrastructure repositories: a concise entry point, navigable architecture, precise contracts, executable examples when available, and separated experiment reports. The references inform the design; they do not transfer correctness guarantees or benchmark outcomes to this project.
