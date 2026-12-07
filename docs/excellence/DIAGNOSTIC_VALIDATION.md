# Diagnostic instrumentation validation

**Branch revision:** `99b7679bf882a834430f4ba936dbb577fae94b2f` at the focused validation smoke. This is not the accepted release revision and no sustained load was run.

- Existing local reference-service driver tests plus the new resource-stop test: four tests passed. Six focused driver/diagnostic tests passed together in 9.249 seconds. A sent row carries a validated request ID and ordered scheduled, queue-entry, send and completion monotonic clocks. A pre-existing stop signal records planned but unoffered work without fabricating a request.
- One local SQLite API test emitted four opt-in diagnostic rows with named OTLP decode, route and ingest stages; the corresponding native telemetry test passed.
- A two-sample, one-second read-only sampler smoke against the task-owned PostgreSQL 16 container exited 0 and emitted activity, advisory-lock, WAL, checkpoint and database counters. It created no stop file.
- One authenticated API GET against the task-owned PostgreSQL database returned 200. Its request-ID-linked diagnostic row contained one pool checkout ping and ten SQL SELECT calls. This proves cross-thread context propagation for that read path.
- One read-only `BEGIN IMMEDIATE` transaction directly through `PgConnection` emitted `pool_open`, `pool_slot_wait`, `db_begin`, `advisory_lock_wait`, `sql_select` and `db_commit` stages. No business write occurred.

Raw local files are in `/home/ai/Documents/ChatGPT/AgentFabric/AgentFabric-Ecosystem-Research/PERFORMANCE_RAW/excellence_20261205/`: `host_preflight_raw.json`, `pg_sampler_smoke.jsonl`, `api_pg_smoke.jsonl`, `pg_transaction_smoke.jsonl`, and the bounded recovery result. They will be sealed with per-file hashes in the qualification addendum. The task-owned PostgreSQL container and API processes were stopped after every smoke. These samples validate instrumentation plumbing, not measurement overhead, sustained throughput or root-cause attribution. A quiet window and safe local durable storage remain prerequisites to the 100K diagnostic.
