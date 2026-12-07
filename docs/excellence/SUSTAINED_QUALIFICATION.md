# Exact sustained 100K/40 qualification: FAIL / corrected rerun BLOCKED

The original two failed campaigns remain preserved. The latest clean instrumented runtime `b47c76b` offered 100,000 native OTLP requests at 40/s, eight senders, queue 200 and a five-second timeout on physical PostgreSQL: **358 unsent, four uncertain timeouts, request p99 186.192 ms, p99.9 970.262 ms, arrival p99.9 12.029 s**. All 452,579 acknowledged spans were readback-verified. See `SUSTAINED_100K40_2026-12-05.md`.

The corrected candidate was **not** run for 100K. The new quiet window was confirmed, but fresh root-volume headroom fell from 18.11 to about 15.5 GiB and stayed below the previously required 20 GiB stable preflight. Only a bounded, separate two-CPU/two-GiB PostgreSQL test instance and short 1K comparisons were used; they were stopped after evidence collection, with state retained. A corrected 1K/40 trial with API timing disabled missed p99 ≤150 and p99.9 ≤500 ms (491.798/626.828 ms) during a WAL/data-file I/O stall. Therefore a 100K campaign would be both resource-unqualified and not supported by the preceding short-tail comparison. Repeating the unchanged workload in this environment would violate the bounded stop rule.

| Exact acceptance requirement | Current verdict |
| --- | --- |
| Zero unsent, timeouts or unexpected rejections at 100K/40 | FAIL on both historical 100K trials; corrected revision BLOCKED, not measured. |
| Complete acknowledged-span verification and zero content mismatch | PASS on both historical failed runs; PASS on corrected short trials only. |
| Request p95 ≤50 ms, p99 ≤150 ms, p99.9 ≤500 ms at 100K/40 | FAIL on historical runs; corrected revision BLOCKED. Corrected short no-log trial 3 failed p99/p99.9. |
| No sustained arrival backlog and full offered-workload accounting | FAIL on historical runs; corrected revision BLOCKED. |
| Three comparable passing sustained trials | BLOCKED; zero corrected 100K trials. |
| Evidence visibility during active sustained ingestion, tenant fairness, mixed authority/connector execution, multi-replica scaling | BLOCKED on corrected revision; no sustained campaign. |

**Prerequisites for any renewed sustained test:** an explicitly exclusive host window; at least 20 GiB stable free on an authorized durable local filesystem after preserving all existing evidence and database state; adequate available RAM; and a controlled physical-storage comparison that shows p99/p99.9 within targets without weakening fsync, synchronous commit, queue, timeout or correctness. The existing unmounted NTFS device is not an authorized PostgreSQL test volume. If the storage stalls persist on a dedicated, instrumented durable volume, isolate device, filesystem, checkpoint and competing I/O behavior before considering a second implementation alternative. No purchase or public deployment is authorized.
