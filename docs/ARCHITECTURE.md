# AgentFabric Architecture

## Design principle

AgentFabric will separate deterministic control-plane facts from nondeterministic
providers. Every future execution must be explainable as a versioned sequence
of durable facts, policy decisions, effects, and evidence references.

## Target layers

1. **Local execution kernel (S01):** canonical event envelope, logical clock,
   deterministic command handling, append-only SQLite history, atomic local
   checkpoints, idempotent creation, replay verification, and local restart
   recovery.
2. **Distributed ownership (S02):** PostgreSQL/outbox durability, fenced
   leases, multi-worker scheduling, contention handling, and distributed
   recovery. S01's SQLite mechanism is deliberately not an S02 protocol.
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
That durable definition is authoritative: a caller cannot replace the task
version, payload, retry policy, or external-action classification at run time.
The idempotency reservation fingerprints this durable start intent, rejecting a
reused key with conflicting inputs or definition while allowing an identical
retry. Checkpoints retain a logical-time cursor and are checked against a pure
replay before use; checkpoint-plus-contiguous-suffix replay has the same result
as full replay.

For an external action, an intent is committed before dispatch. A restart after
that intent, after a provider return lacking a durable task result, or after an
uncertain outcome moves to reconciliation and does not redispatch. Only a crash
after `task_started` but before intent is safe to return to pending because no
external dispatch boundary was reached.

## S02 implementation status

The in-progress PostgreSQL adapter is intentionally separate from the S01
`Journal` port while its lease and recovery invariants are exercised. It uses
PostgreSQL `clock_timestamp()` for lease expiry, a monotonically increasing
fence per workflow, `FOR UPDATE SKIP LOCKED` for ready-queue claims, and an
outbox/effect-result pair keyed by workflow and effect identity. Every state
write, retry schedule, effect-intent authorization, effect-result observation,
and lease renewal validates the current fence in the same transaction.

An outbox row with no result is an ambiguous outcome. It is exposed as pending
reconciliation and is never treated as authorization to redispatch an external
effect. This constrains only durable AgentFabric writes; an unaware external
system still needs its own stable idempotency key or fencing protocol.

This is not yet a replacement for S01's SQLite runtime adapter. Runtime-port
integration, an automated database-restart test, and independent acceptance
remain S02 exit criteria.
