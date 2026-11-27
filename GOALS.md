# AgentFabric Goals

## Vision

AgentFabric is research-quality reliability infrastructure for distributed
agent execution: durable execution, deterministic replay, distributed
scheduling, checkpointing, recovery, sandboxed tools, adaptive policies,
governance, and reproducible evaluation.

## S00 goal

Establish a reproducible, offline Python engineering foundation without
implementing runtime behavior reserved for later stages.

## Non-goals for S00

S00 does not implement a scheduler, persistence backend, model integration,
MCP connection, tool sandbox, deployment, benchmark, or production security
claim.

## S01 goal

Deliver a provider-independent deterministic execution MVP with durable event
facts, atomic checkpoints, recovery, idempotent submission, and replay. An
unresolved external effect must remain visible and require reconciliation.
