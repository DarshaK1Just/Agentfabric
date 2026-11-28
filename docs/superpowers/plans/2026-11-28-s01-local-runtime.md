# S01 Local Runtime Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans or superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** Ship the first reviewable deterministic local backend with durable state and safe uncertain-effect recovery.

**Architecture:** Strict JSON definitions feed a pure transition reducer. SQLite commits the event journal and materialized state atomically; a single live owner dispatches trusted versioned adapters and fails closed on ambiguous effects.

**Tech Stack:** Python 3.11+ standard library, SQLite DELETE journal and synchronous=EXTRA, Linux/POSIX, unittest.

**Spec:** `docs/superpowers/specs/2026-11-28-s01-local-runtime-design.md`

## Global Constraints

- No runtime third-party dependency or paid API requirement.
- S01 single-writer, local disk; no distributed, tenant-isolation, or exactly-once claim.
- Preserve the public design and label later stages as planned.
- Every claimed fix needs executable behavioral evidence. Critical/important findings block readiness.
- Do not import unavailable local prototype or private/employer/assessment source.

## Review Focus

- Alternate identities and mutable caller data must not dispatch a changed committed operation.
- Post-dispatch serialization/persistence failures must not become retryable effects.
- Forged checkpoints with internally consistent digests must fail prefix equivalence.
- Cancellation while a recovered effect is outstanding must not hide its uncertainty.
- A second process, inherited connection, or adapter callback must not create concurrent dispatch.

## Task 1: Strict contracts and state machine

**Files:** `agentfabric/codec.py`, `agentfabric/state.py`, `agentfabric/errors.py`, `tests/test_contracts.py`.

**Interfaces:** `canonical(value) -> str`, `clone(value) -> JSON`, `digest(value) -> str`, `validate_definition(value) -> dict`, `reduce_event(state_or_none, event_type, payload, seq) -> dict`.

- [x] Write tests for canonical identity, bounded strict JSON, definition schema, and legal/illegal transitions.
- [x] Run tests, observe missing implementation failures; implement contracts and reducer.
- [x] Verify tests pass and commit with the design and plan.

## Task 2: Transactional journal and replay

**Files:** `agentfabric/storage.py`, `tests/test_storage.py`.

**Interfaces:** Store(path) context owns DB; `admit(namespace, run_id, definition, inputs)`, `append(namespace, run_id, expected_seq, kind, payload)`, `replay(..., use_checkpoint=True)`, `checkpoint(..., at_seq=None)`, `events(...)`, `close()`.

- [x] Write failing tests for idempotent admission/conflicts, transaction rollback, hash chain/projection corruption, historical checkpoint equivalence and forged snapshots.
- [x] Implement bounded database ownership, schema version check, scalar CAS sequences, event+projection transaction, full/prefix replay validation.
- [x] Verify tests and commit; record the precise durability mode.

## Task 3: Dispatch, uncertainty and reconciliation

**Files:** `agentfabric/runtime.py`, `agentfabric/__init__.py`, `tests/test_runtime.py`.

**Interfaces:** Runtime, ToolRegistry and ToolContext as specified in the design.

- [x] Write failing tests for committed dispatch, versions/kinds, adapter mutation, safe pure restart, effect uncertainty, evidence-bound reconciliation and cancellation.
- [x] Implement trusted versioned registry, committed definition dispatch, intent-before-call, replay-only inspection, synchronous cancellation and stable effect identity.
- [x] Verify complete unit suite and commit.

## Task 4: Independent process-failure validation

**Files:** `tests/test_crashes.py`, `tests/test_adversarial.py`, `tests/crash_worker.py`.

**Interfaces:** Public Runtime API; independent SQLite fake-provider ledger; subprocess OS signals.

- [x] Reproduce SIGKILL before/after intent, during transaction, after external effect and after outcome commit, including a crash while persisting uncertainty.
- [x] Verify independent physical-effect counts, owner exclusion/recovery, generated replay cases, and cancellation with unresolved effect.
- [x] Independently inspect implementation, reproduce defects first, apply minimal fixes with regression tests; no unresolved critical/important defect.

## Task 5: Developer delivery and measured evidence

**Files:** `pyproject.toml`, `Makefile`, `.github/workflows/ci.yml`, `agentfabric/__main__.py`, `examples/`, `benchmarks/`, `docs/public/s01-runtime.md`, `docs/reports/`, README status edits.

- [x] Add commands for verification, a real crash/reconcile demonstration, inspection/replay and bounded local benchmark with raw samples/environment metadata.
- [x] Run full verification and demo from a clean checkout; benchmark local execution/replay without claiming in-flight distributed scale.
- [x] Obtain independent review on a committed SHA; document findings, fixes, remaining stages and actual evidence.
- [ ] Publish a dedicated feature branch and draft PR if repository write access permits; leave main unchanged.
