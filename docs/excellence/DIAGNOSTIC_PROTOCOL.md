# Sustained-ingestion diagnostic protocol

## Scope and source

This branch starts at accepted corrective backend `966d5982eee3f54533d857e4d5edd5a2f9e9579f`. The instrumentation is opt-in and does not change persistence, durability, locking, authorization, rate limits or queue size. A diagnostic result must record this branch's exact commit and dirty state. It does not replace the sealed failed 100K/40 result or the historical 18.8× M2 comparison.

## Clock and request join

`benchmarks/open_loop.py` writes, for every offer, scheduled absolute and monotonic nanoseconds. Sent requests additionally write queue-entry, send and completion times on both clocks and carry `X-Request-Id: afbench-<lane>-<index>`. Unsent offers retain a cause and their scheduled clock. The API's opt-in `AGENTFABRIC_DIAGNOSTIC_LOG` writes a single JSONL row per request with that ID, absolute/monotonic start and end, status and named stage timing. No SQL text, payload, key or provider response is logged. Monotonic deltas are authoritative for duration; UTC is only for joins across processes. A campaign must measure wall-clock drift against the monotonic anchor before accepting cross-process attribution.

PostgreSQL stages include bounded-pool slot wait, checkout ping, new connection, transaction begin/commit, global advisory-lock wait and aggregate SQL verb counts, total duration and maximum. The API records OTLP decode and telemetry ingest durations. Driver request time minus API time is a bounded estimate of connection/network/response overhead; it is not a packet-level network trace.

`benchmarks/sample_diagnostic.py` samples task-owned PostgreSQL activity/wait events, advisory locks, WAL, checkpoints and database counters along with API/driver CPU, RSS, context switches, host CPU pressure, swap, available memory and root-disk I/O. The sampler's own database activity is excluded. Host counters include unrelated services and must not be assigned to AgentFabric without further evidence. Use a 0.5-second interval for the controlled run and report sampler overhead. Preserve raw JSONL, including failures and gaps.

## Controlled execution and safety

1. Obtain a fresh exclusive heavy-workload window. Record all running services and a 60-second idle resource baseline. Keep unrelated port 8787, other PostgreSQL containers and shared services untouched.
2. Verify at least 12 GiB free disk, 8 GiB available memory, no active host swapping or severe I/O pressure, and sufficient margin for the prior approximately 1.4 GiB physical PostgreSQL data growth. If idle pressure is material, mark the campaign BLOCKED rather than contaminating it.
3. Start only the task-owned PostgreSQL instance with `fsync`, `synchronous_commit` and `full_page_writes` on. Use a new schema/workspace and a private key file. Configure one API process, the same 20-connection pool, eight senders, queue 200, five-second timeout, actual native OTLP corpus hash and 40 requests/s. Enable API diagnostic logging before import. Keep the 100K run's count and rate unchanged.
4. Launch the read-only sampler with a new absolute JSONL path, task-owned database URL in a private environment variable, process IDs, `--duration-s 2700 --interval-s 0.5 --min-free-disk-gib 12 --min-memory-gib 8 --disposable`, and a unique `--stop-file`. Pass the same stop file to the driver. The owner must terminate only task-owned API/driver processes if the sampler fails or a guard trips; do not touch other workloads.
5. Run one small diagnostic smoke to validate clock joins and stage coverage, then the one controlled 100K/40 campaign. Exhaustively verify every acknowledged span after traffic stops. Keep uncertain timeout readback separate from acknowledged durability. Capture API/driver/sampler exit codes, resource guard and raw-file checksums.
6. Attribute each >500 ms request and >1 s scheduled arrival to driver queue/producer, API stage, pool wait/ping, advisory lock, SQL/commit, PostgreSQL wait/checkpoint/WAL, CPU pressure or I/O only when synchronized evidence supports it. If attribution is still ambiguous, record BLOCKED and do not make a speculative performance change.

The historical data cannot establish a sustained 40/s capacity boundary. Three comparable repetitions are required for a positive capacity claim; a single clean run would qualify only that run. Higher rates, 1M and multi-replica campaigns require successful correctness and resource gates plus a separate bounded window.
