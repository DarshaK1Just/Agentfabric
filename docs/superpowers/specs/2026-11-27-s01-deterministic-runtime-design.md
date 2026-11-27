# S01 Deterministic Runtime Design

## Intent

Build a small, correct, offline workflow runtime whose execution can be
reconstructed from recorded facts without invoking a live model or tool again.
The runtime is deliberately single-process and sequential; distributed ownership
and leases remain S02 work.

## Core model

- A versioned `WorkflowDefinition` declares ordered typed `TaskDefinition`s.
- A workflow state machine permits `PENDING → RUNNING → {SUCCEEDED, FAILED,
  CANCELED, NEEDS_RECONCILIATION}`; terminal states are immutable.
- A task state machine permits `PENDING → RUNNING → {SUCCEEDED, FAILED,
  CANCELED, UNCERTAIN}`. Invalid transitions fail before journal mutation.
- The canonical source of truth is an append-only journal. A SQLite adapter
  atomically appends an event and replaces the current checkpoint snapshot in
  one `BEGIN IMMEDIATE` transaction.
- The runtime depends on `Journal` and `Provider` protocols, not SQLite or a
  specific model/tool implementation.

## Determinism and replay

Event identifiers are assigned by journal sequence and logical timestamps are
derived from that sequence. Canonical JSON uses sorted keys and strict typed
payloads. Replay consumes the journal only, validates transition legality, and
returns the same materialized workflow state and task outputs; it never calls a
provider.

## Effects and recovery

For an external task, `effect_intended` is durably recorded before provider
invocation. A durable `effect_completed` result permits replay/recovery to use
the recorded result. If a crash/interruption leaves an intent without a result,
recovery converts the task/workflow to an explicit uncertain/reconciliation
state and never reissues the external action. This is at-least-once intent
recording with fail-closed ambiguity, not a claim of exactly-once effects.

## Retries, timeout, cancellation, and idempotency

The provider returns a typed deterministic result: success, retryable failure,
timeout, failure, or uncertain. Retryable failures consume a fixed
definition-level retry budget. Timeouts and uncertain external results are not
retried automatically. `start_workflow` has an idempotency key stored in the
journal adapter; duplicate requests return the same workflow id and do not
append a second creation event. A cancellation request appends a cancellation
event before future task dispatch.

## Persistence and fault injection

SQLite is configured in WAL mode and uses parameterized statements. It is an
adapter, not the runtime interface. A test-only fault hook can terminate the
process after an atomic checkpoint boundary. The subprocess restart test proves
that a durable completed task is not re-run and that replay remains provider
free.

## Non-goals

No scheduler, concurrency, leases, model API, MCP, sandbox, encryption,
network transport, PostgreSQL implementation, or exactly-once external-effects
guarantee is introduced in S01.
