# S02 PostgreSQL Leases Implementation Plan

**Goal:** Deliver a tested PostgreSQL-backed queue, event/checkpoint adapter,
lease fencing, and durable outbox/reconciliation vertical slice.

**Entry evidence:** DK accepted S01 at `c6a6d9e`; result is in the QA handoff.

**Tasks:**

1. Add isolated PostgreSQL fixture and prove connection/version/cleanup.
2. Write failing multiple-connection tests for atomic append/checkpoint and
   `SKIP LOCKED` claims.
3. Implement a PostgreSQL adapter with database-time leases and transactional
   fence validation.
4. Add outbox intent/result and fake sink tests for duplicate/unknown outcomes.
5. Exercise subprocess worker death, expiry, stale-fence rejection, bounded
   retries/backpressure, database restart, and benchmarks.
6. Record real commands/evidence, request DK review, and stop at S02 gate.
