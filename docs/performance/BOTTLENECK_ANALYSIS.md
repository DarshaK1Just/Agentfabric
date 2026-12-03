# Bottleneck analysis

## Established

The old benchmark driver's inline readback causes arrival backlog. Six raw 10K trials show p95 schedule delay within 7–15 ms of the headline p95, while reconstructed POST-only p95 is 11.6–14.7 ms. Inline GET calls total 31–37 seconds per trial. See `BENCHMARK_DRIVER_VALIDATION.md`.

## Hypotheses awaiting measurement

Code inspection shows `BEGIN IMMEDIATE` maps to a PostgreSQL transaction-level advisory lock through `PgConnection.execute`, and `otlp_traces` decodes the body then calls `telemetry.ingest` in a threadpool. These are potential serialization and threadpool paths; this task has not measured lock wait, query count per span, SQL time, pool wait, JSON time, commitment cost, WAL amplification, or query contention. No backend bottleneck or optimization priority is established from source inspection alone.

Next experiment: use a revision-bound disposable PostgreSQL instance, capture `pg_stat_statements` and lock waits, instrument API threadpool/pool acquisition and transaction spans, then compare open-loop rate sweeps with query-only and mixed load. Keep storage durability explicit.
