# ADR 0003: S02 uses PostgreSQL transactions for queue ownership and fencing

## Status

Accepted for the S02 vertical slice.

## Decision

Use a PostgreSQL adapter behind the existing runtime persistence boundary. A
single transaction will claim queued work with `FOR UPDATE SKIP LOCKED`, assign
a monotonically increasing fence, and write durable lease facts. Every lease
renewal, state append, effect-intent authorization, and completion checks the
same current fence. A stale owner cannot renew or finalize after a later fence.

The outbox records an effect intent before a fake external sink is called. A
missing durable result is reconciliation, never automatic redispatch. Replay is
provider-free and consumes durable facts only.

## Invariants

- Database time, not worker wall time, determines lease expiry.
- A workflow transition and materialized checkpoint remain atomic.
- Claiming is bounded by queue capacity and retry policy.
- At most one durable effect intent/result exists for an idempotency key.
- No implementation claims exactly-once external effects.

## Scope

The first slice is local, disposable PostgreSQL 16 and deterministic fake
workers. It is not Kubernetes, a production service, or a distributed SLO.
