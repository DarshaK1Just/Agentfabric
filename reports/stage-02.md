# Stage S02 — PostgreSQL Scheduling and Recovery

**Status:** IN PROGRESS — not submitted for independent acceptance.

## Implemented vertical slice

- PostgreSQL-backed ready queue using `FOR UPDATE SKIP LOCKED`.
- Database-time leases with monotonically increasing fencing tokens.
- Fenced renewal, event/checkpoint append, effect-intent authorization,
  effect-result observation, and durable retry scheduling.
- Queue-capacity bound and durable, idempotent retry budget per workflow.
- Outbox intents and single-assignment result facts. An intent without a result
  remains pending reconciliation; it is never automatically redispatched.

## Current verified commands

```bash
make verify
export AGENTFABRIC_S02_DSN='postgresql://USER:PASSWORD@HOST:PORT/DATABASE'
make test-s02
```

On the isolated local fixture, `make verify` passed with 50 tests and 13
intentional PostgreSQL skips. `make test-s02` passed 13 tests, including two
independent worker processes, stale fencing, retry-bound/idempotence, and
subprocess death immediately after a durable effect intent.

## Known limitations and remaining gate

- The adapter is not yet wired into the S01 runtime `Journal` port.
- An automated database restart/reconnect test is still required.
- The current queue lock is a correctness-first bounded-admission mechanism,
  not a throughput-optimized scheduler.
- A database fence prevents stale AgentFabric writes; it cannot by itself fence
  an external system that ignores the supplied stable effect key.
- No S02 PASS claim is valid until a committed candidate has a fresh,
  SHA-keyed independent QA PASS verdict.
