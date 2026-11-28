# AgentFabric

AgentFabric is a research-quality distributed-agent reliability runtime. S01
delivers a deliberately small, offline, sequential core: typed workflows,
validated event-driven state machines, an append-only SQLite journal, atomic
checkpoints, idempotent workflow creation, deterministic replay, bounded retry,
cancel/timeout traces, and fail-closed uncertain external effects.

## Quick start

The repository includes a local `uv` bootstrap under `.tools/uv`. Use the
managed Python 3.11 environment established by S00.

```bash
make verify
make demo
make benchmark
```

`make demo` visibly performs a workflow creation, intentionally exits a child
process after a committed checkpoint, restarts against the same database,
dispatches only the remaining task, replays the journal, and prints
`validated_result=success`.

## Safety semantics

- Journal events and resulting checkpoints are persisted atomically in SQLite
  using an immediate transaction.
- Replays consume recorded events and never invoke a provider.
- An identical duplicate idempotency key returns the original workflow id
  without a second creation event; a key reused with a different canonical
  definition or inputs is rejected.
- On an incomplete external effect, recovery records uncertainty and transitions
  to `needs_reconciliation`; it never repeats the external action.
- S01 does **not** claim exactly-once effects, distributed scheduling, leases,
  a sandbox, model integration, or production readiness.

## Evidence

See [S01 report](reports/stage-01.md), [architecture](docs/ARCHITECTURE.md),
[threat model](docs/THREAT_MODEL.md), and [S02 recommendation](PLANS.md).
