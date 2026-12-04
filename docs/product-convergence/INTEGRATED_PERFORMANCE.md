# Integrated performance and scale qualification

**Status: BLOCKED for new load measurements.** The new exclusive host window has not been confirmed. No integrated rate sweep, clean 100K, multi-replica or 1,000-overlapping authoritative-workflow trial has been run on this branch. Do not reuse M2 telemetry throughput as an integrated product or execution capacity number.

## Preserved M2 result

The three comparable mixed 1K/50 PostgreSQL trials improved request p95 from 237.021/187.722/270.413 ms on the M1 behavior to 12.587/13.184/12.256 ms with the set-based all-new single-trace path. Query p95 on the optimized mixed trials was 10.021/10.219/9.592 ms. The scoped-lock experiment regressed and was reverted. These are request/query measurements on M2 revisions, not on the integrated M3/M4/Studio candidate. See `docs/performance/PERFORMANCE_OPTIMIZATION_REPORT.md` and its raw trial records.

The 100K/100 offered-envelope exploratory trial failed complete accounting: 100,000 offered, 98,863 sent, 1,137 unsent, seven timed out with 28 later visible spans, 448,981 acknowledged spans readback-verified, 4,983 spans from unsent offers absent. Sent-request p99.9 was 594.879 ms, maximum 5,005.313 ms; scheduled-arrival p99.9 was 9,004.056 ms, maximum 9,415.029 ms. API RSS was 81.2 MB, driver peak RSS 140.0 MB, schema storage 1.178 GB for 449,009 spans and host WAL delta 1.417 GB. The trial does not establish a sustainable 100/s boundary; query and connector work were absent. Readback visibility does not prove crash durability.

## Next exclusive-window campaign

1. Record exact backend/Studio/Go heads and dirty states, host CPU/RAM/storage, competing workloads, PostgreSQL settings/durability, API/worker counts, pools, rate limits and dataset hashes. Leave port 8787 and unrelated PostgreSQL containers untouched. Use a disposable task-owned database.
2. Recalibrate the independent open-loop driver against a local reference service above intended rates. Run three low-rate integrated ingestion-only, query-only and mixed repetitions. Separate scheduled delay, request duration, acknowledgement, in-load visibility, full-history verification and verified goodput. Preserve timeouts as uncertain and every unsent offer as a failure of the workload gate.
3. Run 100K at a lower rate demonstrated stable by those repetitions, then raise through bounded sweeps only while backlog recovers and resource stop conditions hold. Capture CPU/core efficiency, memory, pool waits, SQL/lock timing, WAL, storage and tenant fairness. Include connector pull/projection traffic and retained-history queries. Report default and capacity-test rate limits separately.
4. Compare the integrated candidate to the same host and data on the frozen M2 persistence revision with equivalent correctness/durability. Qualify multi-replica behavior and in-process microbenchmarks separately. Keep authoritative workflow overlap and cost-per-verified-success as distinct campaigns; do not infer them from spans.

Until these runs are complete, evidence visibility p95, sustainable integrated throughput, burst recovery, failure behavior, 100K clean qualification, sub-millisecond hot paths and 100 million workflows/day are **unqualified**. The raw M2 archive is checksummed in the source package, and unfavorable runs remain intact.
