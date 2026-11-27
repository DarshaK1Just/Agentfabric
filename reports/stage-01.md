# Stage S01 — Deterministic Runtime MVP Report

**Status:** PASS — self-verified; S01-specific independent DK acceptance pending.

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
  the original ID without another creation event.
- Bounded retries, typed timeout/failure/cancellation evidence, and structured
  task outputs in the journal.
- Deterministic fake provider and provider-free replay.
- External effect intent-before-call. Uncertain effects, an intent without a
  result, and a completed effect lacking a durable task result all transition to
  `needs_reconciliation`; no external action is automatically repeated.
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
- Pytest: **28 passed** (including definition-recovery and external-result
  regression tests).
- Demo: child interruption exit `17`; recovery state `running`; only `finalize`
  dispatched after restart; replay state `succeeded`; validated result `success`.
- Real subprocess test terminates a process after durable external intent then
  confirms restart does not invoke the external provider.

## Synthetic benchmark

Run on commit `768c34805b2d974d5bbe60bc152158d68adfc40b`, CPython 3.11.18,
Linux 6.8.0-149-generic x86_64, 16 logical CPUs, with deterministic fake
providers. Workload: 10 warm-up workflows and 100 one-task workflows, four
journal events per workflow. Values are milliseconds unless noted.

| Metric | Result |
| --- | ---: |
| Execution latency p50 / p95 / p99 | 4.853 / 6.530 / 8.764 |
| Replay latency p50 / p95 / p99 | 0.063 / 0.093 / 0.147 |
| Recovery latency p50 / p95 / p99 | 0.042 / 0.068 / 0.072 |
| Workflow throughput | 141.762 / second |
| Journal events in workload | 567.048 / second |
| Isolated event+checkpoint persistence | 502.117 / second |
| Runtime / isolated-event database size | 155,648 / 45,056 bytes |
| Process peak RSS | 28,416 KiB |

Two earlier equivalent 100-sample runs on `e2b2ea7` showed host variability,
including execution p99 values of 490.539 ms and 44.796 ms. They are retained
as evidence that these synthetic measurements are not production SLOs. No
optimization was performed; therefore no before/after performance claim or
bottleneck profile is made.

## Risks and limitations

- **P0:** none found in self-verification.
- **P1:** none found in self-verification.
- **P2:** an S01-specific independent DK review is pending. The only available
  QA report reviewed S00 (`0f41c9d`) and found no P0; its P1 request to make
  local journal/checkpoint/replay S01 scope explicit is addressed by this stage
  and by the S02 boundary below.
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
