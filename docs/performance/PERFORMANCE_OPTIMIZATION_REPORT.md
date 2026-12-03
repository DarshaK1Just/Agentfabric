# M2 performance optimization report — 2026-12-03

All results use a dedicated PostgreSQL 16.15 instance on physical NVMe storage with `fsync=on`, `synchronous_commit=on`, and `full_page_writes=on`. The 1K mixed workload offers 50 native OTLP envelopes/s (4,474 spans) and 50 independent indexed trace queries/s against 4,510 preloaded spans. Each row is three separate trials with the same corpus, seed, limits, single API process, eight ingestion senders and eight query senders. Post-run verification checked every acknowledged span and all 1,000 query requests per trial. Environment and raw per-request records reside in the checksummed evidence package.

| Revision | Change | Ingest p95 ms, trials | Ingest arrival-delay p95 ms, trials | Query p95 ms, trials |
| --- | --- | --- | --- | --- |
| `346f33f` | M1 behavior, harness only | 237.021, 187.722, 270.413 | 1134.146, 1056.795, 3741.025 | 24.182, 15.348, 26.244 |
| `1945761` | Coalesce trace-row writes per envelope | 15.721, 85.587, 18.736 | 1.467, 3.914, 1.691 | 9.384, 18.428, 10.318 |
| `9c3ddb7` | PostgreSQL set-based all-new single-trace export | 12.587, 13.184, 12.256 | 1.552, 1.556, 1.349 | 10.021, 10.219, 9.592 |

The bulk path reduces per-span SQL round trips for the common all-new single-trace envelope. It inserts the trace once, checks for existing spans once, reserves a contiguous sequence range, inserts all span rows and all provenance rows as sets, then applies incident observations inside the same transaction. Existing duplicate, conflicting, multi-trace and SQLite paths retain the prior logic. PostgreSQL and SQLite M1 telemetry, migration and incident suites each passed 24 tests. This is a controlled latency improvement for this workload; it is not a claim of general saturation throughput or crash-recovery certification.

An attempted per-trace advisory lock (`82159a7`) regressed the 1K ingestion-only workload at 50/s to p95 203.066, 58.865 and 141.003 ms, with idle-in-transaction samples. It was reverted in `065a9be`; the unfavorable raw trials remain. The global lock is still present. The coalescing change alone had unstable ingestion-only 50/s and 100/s results, so its isolated gain cannot be generalized from the mixed workload. The set-based path has three consistent mixed and ingestion-only 100/s trials, but longer runs and broader trace distributions are required for a sustainable capacity claim.

No Go service, queue, durability reduction, schema migration or new infrastructure was introduced. Authenticated workspace routing, first-write-wins conflict handling, partial success, source hashes, contiguous watermarks and historical readback verification remain in the path.
