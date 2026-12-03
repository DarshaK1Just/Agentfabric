# Scale qualification — 2026-12-03

This campaign exercises native OTLP *telemetry envelopes*, not completed authoritative workflows. The 100K corpus is the Ecosystem Lab V2 `otlp_traces.jsonl.gz`; the first 10K envelopes contain 45,282 spans. All trials use one API process, a task-owned PostgreSQL 16.15 instance on physical NVMe-backed storage with normal durable settings, eight senders and a queue bounded at 200. The driver streams the compressed corpus, stops at the declared count and verifies after traffic stops. Query-only and mixed 1K trials are in `PERFORMANCE_BASELINE.md` and `PERFORMANCE_OPTIMIZATION_REPORT.md`.

| Scale / offered rate | Source | Ingest p95 / p99 ms | Arrival-delay p95 / p99 ms | Correctness |
| --- | --- | --- | --- | --- |
| 1K / 100 envelopes/s, three trials | `9c3ddb7` | 14.493/24.748; 11.783/19.126; 14.290/18.140 | 0.696/1.097; 0.653/1.045; 0.696/1.358 | 4,474/4,474 verified each |
| 10K / 50 envelopes/s, pre-bulk | `1945761` | 45.967/509.975 | 342.578/2270.900 | 45,282/45,282 verified; overloaded |
| 10K / 50 envelopes/s, three trials | `9c3ddb7`, `cb08e28`, `6b7a29c` (identical backend code) | 14.596/19.342; 21.483/61.245; 16.936/53.825 | 0.696/1.264; 1.290/1098.974; 0.868/625.470 | 45,282/45,282 verified each |
| 10K / 100 envelopes/s, one exploratory trial | `6b7a29c` | 15.061/36.979 | 0.890/287.175 | 45,282/45,282 verified |

All these trials sent every scheduled request with zero duplicate, rejected, timed-out, conflicting or missing spans. The 10K/50 repetitions show transient backlog in two trials despite low p95. One trial stalled around offer 735 for nearly two seconds; a second had a shorter stall. The cause is unresolved. Report p99.9 and maxima from the raw summaries rather than flattening them into a single throughput claim. The 10K/100 trial is a rate probe, not a three-trial qualification. At 10K/50, optimized schema storage was 123.3–123.4 MB (about 2.72 KB/span) and host WAL delta 126.2–137.7 MB; the earlier coalescing-only 10K result used 136.4 MB schema and 155.2 MB WAL. Host WAL delta can include unrelated database activity, so it is an upper-level shared-instance counter, not a per-trace WAL attribution.

The 100 million workflows/day objective implies about 1,157 workflows/s average and 5,787 workflows/s at a fivefold peak; at 20 spans/workflow, about 23,148 spans/s average and 115,741 spans/s peak. These are planning arithmetic, far above the measured telemetry rate. The 1,000 overlapping outstanding authoritative workflow, 25% cost-per-verified-success, 1M/10M/100M workflow, long-history, tenant-skew, delayed-observation and failure-campaign targets remain **BLOCKED/unqualified** on this host. Do not infer workflow throughput or infinite scalability from telemetry ingestion.
