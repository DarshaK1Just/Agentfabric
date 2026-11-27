# Threat Model

## Assets

- Execution history, checkpoints, policy decisions, evaluation datasets, tool
  inputs/outputs, secrets presented to approved adapters, and audit evidence.

## Trust boundaries

- User and model output → runtime command validation.
- Runtime → durable store and scheduler.
- Runtime → model/MCP/tool adapters.
- Evaluator → policy promotion decision.
- CI/dependency resolver → build artifact.

## Principal threats and required controls

| Threat | Risk | Planned control |
| --- | --- | --- |
| Replay divergence | Wrong action or irreproducible conclusion | Versioned event schema, logical time, captured nondeterministic inputs, replay tests (S01) |
| Duplicate effect after crash/partition | Financial or operational harm | Durable intent, idempotency keys, fencing tokens, reconciliation (S02) |
| Lease split-brain | Concurrent ownership | Monotonic fencing and expiry validation at every effect boundary (S02) |
| Prompt/tool injection | Unauthorized tool behavior | Typed commands, capability allowlists, untrusted-data isolation, provenance (S03) |
| Sandbox escape/resource abuse | Host compromise or denial of service | Least privilege, isolation tiering, resource limits, network policy, audit (S03) |
| Poisoned evaluation/adaptation | Unsafe policy promotion | Dataset/version provenance, holdouts, governance gate, rollback (S04) |
| Dependency compromise | Malicious build/runtime code | Committed lockfile, pinned CI actions, review, vulnerability policy (S00+) |
| Sensitive logs/evidence leakage | Privacy/security loss | Redaction policy, tenant isolation, access controls, retention rules (S05/S07) |

## S00 limits

This document defines intent, not implemented security controls. S00 has no
networked runtime, secrets, sandbox, persistence, or deployment surface.

## S01 implemented boundaries

- Event/checkpoint writes use parameterized SQLite statements inside an
  immediate transaction and are covered by rollback-injection tests.
- The reducer rejects malformed order and illegal transitions.
- Replay is provider-free; duplicate workflow requests are journal-backed.
- Incomplete external intents fail closed into reconciliation. This is evidence
  of ambiguity handling, not a defense against a malicious provider or host.
