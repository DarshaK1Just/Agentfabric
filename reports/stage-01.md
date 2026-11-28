# Stage S01 — Deterministic Runtime MVP Report

**Status:** LOCAL CORRECTION PASS — independent DK re-acceptance pending; S02
is blocked.

## Commits

- `0f41c9d` — S00 engineering foundation.
- `da130d6` — typed models, pure replay, SQLite journal, runtime, fakes,
  crash/restart tests, demo, and initial benchmark harness.
- `e2b2ea7` — Make targets, README, ADR, operational documentation, and
  separate event-persistence benchmark measurement.
- `1b35147` — regression fix: an external effect completion without a durable
  task result is still reconciled rather than resumed.
- `768c348` — recovery reconstructs the full workflow definition from the
  durable start event.
- `69950a1` — documentation update that was subsequently rejected by DK due to
  P0/P1 semantic gaps.
- `59b0517` — correction: durable definition authority, intent fingerprinted
  idempotency, crash-boundary recovery, checkpoint cursor/history validation,
  and scalar append sequencing.
- `24f2783` — independent-review correction: validate every historical
  checkpoint against its exact deterministic event prefix before suffix replay.
- `a77a7b2` — P1 correction: bounded restart recovery for interrupted
  nonexternal tasks, cancellation-to-reconciliation for ambiguous external
  outcomes, and explicit checkpoint schema-version validation.
- `c51593f` — P1 correction: recovery emits a durable workflow failure when a
  task failure or timeout committed before its workflow terminal marker.
- Durable start events serialize the full typed definition, so a restarted
  process can recover its definition from the journal rather than reconstruct
  it externally.

## Implemented S01 capabilities

- Versioned `WorkflowDefinition` and `TaskDefinition` contracts, including a
  full definition payload in the durable start event, with task-count and retry
  bounds.
- Explicit workflow and task state machines; a pure reducer rejects illegal
  transition order and nonmonotonic logical time.
- Append-only SQLite event journal and materialized checkpoint committed in one
  immediate transaction. The runtime only sees a journal port.
- Deterministic workflow IDs from idempotency keys; duplicate creation returns
  the original ID only when its canonical start intent is identical. A reused
  key with conflicting definition or input is rejected.
- The durable definition is authoritative for `run`; a caller cannot alter task
  payload, workflow version, retry policy, or external-action classification.
- Checkpoints carry a logical-time cursor. Full replay is compared with the
  materialized checkpoint before use; checkpoint-plus-contiguous-suffix replay
  is tested equivalent to full replay. Version 1 is explicit; legacy
  unversioned snapshots are accepted as version 1, while unknown versions fail
  closed.
- Bounded retries, typed timeout/failure/cancellation evidence, and structured
  task outputs in the journal.
- Deterministic fake provider and provider-free replay.
- External effect intent-before-call. A crash after durable intent, during or
  after provider execution, after uncertainty persistence, or before the final
  result transitions to `needs_reconciliation`; no external action is
  automatically repeated. Only a crash after `task_started` but before intent
  resumes pending because no external boundary was reached.
- One-command demo, tests, and synthetic benchmark.

## Verification evidence

Final commands:

```bash
make verify
make demo
./.tools/uv/uv run python benchmarks/s01_runtime.py \
  --db .agentfabric-benchmark-final.db --samples 100 --warmup 10
```

Observed verification result:

- `uv lock --check` and locked sync: PASS.
- Ruff: PASS.
- Strict mypy across `src`, `tests`, and `benchmarks`: PASS.
- Pytest: **50 passed** (including P0/P1 definition and idempotency regressions,
  checkpoint/suffix equivalence, malformed checkpoint detection, and five real
  subprocess crash boundaries).
- Demo: child interruption exit `17`; recovery state `running`; only `finalize`
  dispatched after restart; replay state `succeeded`; validated result `success`.
- Real subprocess test terminates a process after durable external intent then
  confirms restart does not invoke the external provider.
- DK's current SHA-specific probe passed all lost-acknowledgement, external
  lifecycle, nonexternal interruption, cancellation, checkpoint-integrity, and
  replay-cursor checks after the `a77a7b2` correction. Independent acceptance
  is still pending a new SHA-keyed QA verdict.
- DK subsequently found and reproduced a crash after `task_failed` but before
  `workflow_failed`; `c51593f` adds repeated-recovery regressions for failed
  and timed-out tasks and passes the exact new probe. Acceptance remains pending.

## Synthetic benchmark

Run on correction commit `a77a7b2ffc0b8dd7cf07801c1385cd15144eb95e`, CPython 3.11.18,
Linux 6.8.0-149-generic x86_64, 16 logical CPUs, with deterministic fake
providers. Workload: 10 warm-up workflows and 100 one-task workflows, four
journal events per workflow. Values are milliseconds unless noted.

| Metric | Result |
| --- | ---: |
| Execution latency p50 / p95 / p99 | 6.138 / 10.198 / 13.548 |
| Replay latency p50 / p95 / p99 | 0.089 / 0.211 / 2.563 |
| Recovery latency p50 / p95 / p99 | 0.134 / 0.253 / 0.334 |
| Scalar next-logical-time p50 / p95 / p99 | 0.005 / 0.013 / 0.018 |
| Workflow throughput | 107.091 / second |
| Journal events in workload | 428.365 / second |
| Isolated event+checkpoint persistence | 374.146 / second |
| Runtime / isolated-event database size | 282,624 / 69,632 bytes |
| Process peak RSS | 27,904 KiB |

The append path formerly deserialized all workflow events only to derive the
next logical time. It now uses a scalar indexed SQLite `MAX(logical_time)` query
inside the same immediate transaction; its measured lookup latency is recorded
above. The update preserves contiguous-time validation at insert and does not
relax full replay validation. These synthetic figures are not production SLOs.

## Risks and limitations

- **P0:** no unresolved issue in local verification. DK's prior P0 definition
  override reproduction is covered by a regression test and correction.
- **P1:** no unresolved issue in local verification. Prior idempotency,
  crash-recovery (including terminal-marker interruption), cancellation,
  checkpoint-schema/cursor, and append-read
  findings have regressions.
- **P2:** independent DK re-acceptance of the current post-`c51593f` HEAD is
  pending; local evidence
  is not a substitute for that review.
- S01 is single-process and sequential. It has no worker leases, fencing,
  distributed scheduler, PostgreSQL adapter, outbox, sandbox, model integration,
  auth, encryption, metrics endpoint, or production load evidence.
- SQLite WAL improves local crash resilience but is not a distributed consensus
  or exactly-once-effect protocol.

## S02 recommendation and acceptance gate

Implement partitioned scheduling and durable worker ownership only after
specifying a fencing-token protocol. Add a PostgreSQL journal/outbox adapter,
lease expiry/renewal, worker-death and database-restart tests, duplicate
delivery tests, and reconciliation operations. S02 passes only if a stale lease
holder is rejected at each effect boundary and fault-injection tests demonstrate
that no second durable result is committed.
