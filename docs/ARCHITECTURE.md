# AgentFabric Architecture

## Design principle

AgentFabric will separate deterministic control-plane facts from nondeterministic
providers. Every future execution must be explainable as a versioned sequence
of durable facts, policy decisions, effects, and evidence references.

## Target layers

1. **Execution kernel (S01):** canonical event envelope, logical clock,
   deterministic command handling, and replay verifier.
2. **Durability and distribution (S02):** append-only history, checkpoints,
   fenced leases, idempotency, and recovery.
3. **Boundary adapters (S03):** models, MCP, and tool execution behind
   capability-limited, traced interfaces.
4. **Policy and evaluation (S04):** versioned datasets, evaluator outputs,
   adaptive policy proposals, and governed rollout.
5. **Workloads (S05):** RCA and financial decision examples that exercise the
   same kernel rather than fork it.
6. **Operations (S06–S08):** chaos testing, telemetry, deployment topology,
   reproducibility package, and release readiness.

## Invariants to preserve

- A replay never silently consults wall time, random state, an unversioned
  dependency, or a live provider.
- An effect has a durable intent and idempotency/fencing semantics before it is
  attempted.
- A policy decision names its version, inputs, evidence, and authority.
- User/tool input is untrusted at every boundary.

## S00 implementation

S00 contains no execution kernel. `agentfabric.runtime_contract` is only an
immutable installation and determinism smoke contract; it must not be treated
as the S01 event model.

## S01 implementation

The S01 core has four clean boundaries: immutable workflow/event models, a pure
replay reducer, journal/provider ports, and a SQLite adapter. Runtime commands
write event-plus-checkpoint transactions through the journal port; no runtime
public interface exposes a database connection. Logical time comes from journal
sequence, and replay uses no provider. The single-process sequential executor
is intentionally not a scheduler. The start event carries the complete typed
workflow definition so recovery does not depend on an unrecorded caller copy.
