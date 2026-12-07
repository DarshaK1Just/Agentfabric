# PR #1 Audit Remediation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans or superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Independently reproduce, disposition, and correct valid PR #1 review findings without weakening S01’s durable-state contracts.

**Architecture:** Treat all review comments as hypotheses. Preserve the journal/reducer as authority; add attempt-specific reconciliation identity alongside the stable provider effect key. Use deterministic local SQLite and process probes for persistence evidence, and record only fresh evidence tied to the final tree.

**Tech Stack:** Python 3.11+ standard library, `unittest`, SQLite, POSIX subprocess/fork where already supported.

**Spec:** `docs/superpowers/specs/2026-11-28-s01-local-runtime-design.md`

## Global Constraints

- Keep provider `effect_key` stable across retries; do not auto-retry uncertain effects.
- Reject ambiguous outcomes and corrupt persistence as public, fail-closed errors.
- Use committed definitions only; preserve canonical JSON output and replay-without-dispatch.
- Retain public API compatibility unless an evidenced safety fix requires an additive versioned change.
- Do not commit, push, or merge this PR during this audit.

## Review Focus

- Stale `not_applied` evidence must not permit redispatch after a later uncertain attempt.
- Bounded canonical JSON must reject expansion before producing an unbounded encoded string.
- Existing-only inspection must never recreate a renamed/missing database.
- A checkpoint must correspond to a real integer event and prove its historical prefix, not merely final projection divergence.
- Provider accounting must expose every invocation, including duplicate keys and URI-special filesystem paths.

### Task 1: Build deterministic reproductions and finding ledger

**Files:**
- Modify: `tests/test_adversarial.py`, `tests/test_storage.py`, `tests/test_review_regressions.py`, `tests/test_cli.py`, `tests/test_contracts.py`, `tests/test_crashes.py`, `tests/test_runtime.py`
- Create: `docs/reports/pr1-audit-2026-11-28.md`

- [x] Add one isolated test/probe for every technically plausible inline finding and run it against the unmodified implementation.
- [x] Record each review-comment ID, reproduction command/result, and initial disposition.

### Task 2: Correct durable runtime and storage root causes

**Files:**
- Modify: `agentfabric/codec.py`, `agentfabric/state.py`, `agentfabric/runtime.py`, `agentfabric/storage.py`, `agentfabric/__main__.py`
- Test: the regression cases from Task 1

- [x] Make canonical encoding size-bounded during traversal/encoding while preserving exact existing output under the limit.
- [x] Bind effect reconciliation to the current uncertain attempt while retaining the stable provider effect key.
- [x] Reject all foreign user SQLite schema objects and malformed checkpoint/hash envelopes fail-closed.
- [x] Add existing-only store/runtime opening for inspection commands.
- [x] Run each associated regression red before the production change and green afterward.

### Task 3: Correct evidence fixtures and test quality

**Files:**
- Modify: `examples/durable_demo.py`, `tests/crash_worker.py`, relevant existing test modules

- [x] Make ledger calls non-deduplicating and validate special-character filesystem paths.
- [x] Strengthen exact public exception assertions, checkpoint forgeries, mutation boundary, step-limit, and process deadlines.
- [x] Preserve `unittest` conventions and independently prove each strengthened test detects the targeted regression.

### Task 4: Fresh validation and evidence report

**Files:**
- Modify: `docs/reports/pr1-audit-2026-11-28.md`, `docs/reports/evidence/pr1-2026-11-28/*`

- [x] Run full tests, compilation, demo, available Python-version matrix, kill probes, and a fresh benchmark.
- [x] Record final commit/tree identifiers, raw outputs or paths, each finding’s disposition/reproduction/fix/regression/validation, and unresolved P0/P1 blockers.
- [x] Inspect the final diff and report results without committing, pushing, or merging.
