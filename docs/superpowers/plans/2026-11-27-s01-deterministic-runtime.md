# S01 Deterministic Runtime Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement a durable, deterministic, offline sequential workflow runtime with clean replay and fail-closed effect recovery.

**Architecture:** The runtime is driven by immutable definitions and typed events. It consumes abstract journal and provider ports; SQLite atomically persists journal and checkpoint state, while deterministic fake providers support reproducible test and demo scenarios.

**Tech Stack:** Python 3.11 standard library, SQLite, pytest, Hypothesis.

**Spec:** `docs/superpowers/specs/2026-11-27-s01-deterministic-runtime-design.md`

## Global Constraints

- No runtime dependency beyond the Python standard library.
- Replay never invokes a provider or reissues an effect.
- An incomplete external effect is uncertain and needs reconciliation, never automatic retry.
- SQLite is an adapter behind ports; no runtime public API exposes SQLite types.
- All default tests and demo workflows run offline.

## Review Focus

- Replay must reject malformed or illegal event sequences rather than silently normalize them.
- A duplicate idempotency key must not append a duplicate workflow-created event.
- Crashing after an external-effect intent must not cause the restart to invoke it again.
- Retry limits, timeout, and cancellation must produce terminal evidence.
- Serialized events/checkpoints must not depend on dict iteration order or wall time.

## File Structure

- `src/agentfabric/models.py`: immutable definitions, event/state/result types and transition validation.
- `src/agentfabric/ports.py`: journal and provider protocols.
- `src/agentfabric/sqlite_journal.py`: transactional SQLite journal/checkpoint/idempotency adapter.
- `src/agentfabric/replay.py`: provider-free event application and state reconstruction.
- `src/agentfabric/runtime.py`: command handling, retries, cancellation and recovery.
- `src/agentfabric/fakes.py`: deterministic model/tool provider and failure injector.
- `src/agentfabric/demo.py`, `Makefile`: local process interruption/restart/replay demonstration.
- `tests/`: unit, property, persistence, replay, ambiguity and subprocess tests.
- `benchmarks/s01_runtime.py`: synthetic reproducible measurements.

### Task 1: Typed definitions, states, events, and replay reducer

**Files:**
- Create: `src/agentfabric/models.py`, `src/agentfabric/replay.py`
- Create: `tests/test_models.py`, `tests/test_replay.py`

**Interfaces:**
- Produces: `WorkflowDefinition`, `TaskDefinition`, `Event`, `WorkflowSnapshot`, `apply_event(snapshot, event) -> WorkflowSnapshot`.

- [ ] Write tests for legal/illegal transitions, canonical serialization, and replay of recorded success without a provider.
- [ ] Run focused tests and observe failure because modules do not exist.
- [ ] Implement minimal immutable models and a pure reducer.
- [ ] Run focused tests and property tests to green.

### Task 2: Journal port and transactional SQLite adapter

**Files:**
- Create: `src/agentfabric/ports.py`, `src/agentfabric/sqlite_journal.py`
- Create: `tests/test_sqlite_journal.py`

**Interfaces:**
- Produces: `Journal.append(workflow_id, event, checkpoint)`, `Journal.events(workflow_id)`, `Journal.checkpoint(workflow_id)`, and idempotency lookup/reservation.

- [ ] Write tests for append order, restart loading, rollback on injected transaction failure, and duplicate idempotency reservation.
- [ ] Observe failing tests before implementation.
- [ ] Implement WAL SQLite adapter with parameterized SQL and an atomic event/checkpoint transaction.
- [ ] Verify persistence tests green.

### Task 3: Runtime, deterministic providers, recovery, and ambiguity safety

**Files:**
- Create: `src/agentfabric/runtime.py`, `src/agentfabric/fakes.py`
- Create: `tests/test_runtime.py`, `tests/test_recovery_subprocess.py`

**Interfaces:**
- Produces: `Runtime.start`, `Runtime.run`, `Runtime.cancel`, `Runtime.recover`, `Runtime.replay`.

- [ ] Write tests for retry budget, timeout, cancellation, duplicate request, deterministic replay, uncertain external outcome, and real subprocess crash/restart.
- [ ] Observe the missing-runtime failure.
- [ ] Implement the minimum command handlers and deterministic fake providers.
- [ ] Verify complete runtime and subprocess tests green.

### Task 4: Demo, benchmark, documentation, and S01 gate

**Files:**
- Create: `src/agentfabric/demo.py`, `benchmarks/s01_runtime.py`, `Makefile`, `README.md`, `reports/stage-01.md`, `reports/overnight.md`, `docs/adr/0002-s01-event-journal.md`
- Modify: `AGENTS.md`, `GOALS.md`, `PLANS.md`, `STATUS.md`, `docs/ARCHITECTURE.md`, `docs/THREAT_MODEL.md`

- [ ] Write a smoke test that invokes the demo module with a temporary database and asserts recovery/replay markers.
- [ ] Observe it fail before the module exists.
- [ ] Implement one-command demo, test, and benchmark commands; record measured—not invented—results and S02 recommendations.
- [ ] Run lock check, lint, type check, full tests, demo, and benchmark; record exact output.
