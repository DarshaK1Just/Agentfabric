# Benchmark driver validation — 2026-12-03

## Preserved 10K evidence audit

The previous `benchmarks/native_otlp_acceptance.py` schedules each POST, waits for its response, then performs a GET and exhaustive comparison before scheduling the next POST. Its headline latency is scheduled arrival to POST response. The raw records allow POST-only duration to be reconstructed as `scheduled_to_response_ms - schedule_delay_ms`.

| Preserved trial | Headline p95 ms | Schedule delay p95 ms | Derived POST p95 ms | Total inline GET time s |
| --- | ---: | ---: | ---: | ---: |
| final 1 | 265.401 | 258.690 | 11.692 | 31.4 |
| final 2 | 606.647 | 599.904 | 12.236 | 32.7 |
| final 3 | 309.912 | 303.358 | 11.567 | 31.6 |
| clean 1 | 11871.752 | 11863.951 | 14.719 | 36.7 |
| clean 2 | 1586.890 | 1580.948 | 12.307 | 32.8 |
| clean 3 | 4741.994 | 4735.171 | 14.165 | 35.0 |

These six files are preserved in `AgentFabric-Ecosystem-Research/RAW_RESULTS`; none were rewritten. Each reports 45,282 accepted and readback-verified spans with no HTTP error. The readback occupies roughly one third of a 100-second arrival schedule in the same thread. The large headline variation is therefore driver backlog. This does **not** establish PostgreSQL saturation, durable acknowledgement latency, or independent query capacity. The final files carry a manually supplied backend label, and the clean files say only `postgres`; neither attests an exact running revision.

## New driver

`benchmarks/open_loop.py` uses one producer, a bounded ingestion queue, independent sender threads with reusable HTTP connections, and an optional independent query queue. It writes every scheduled request to JSONL, including queue-full, HTTP failures and timeouts. It reports schedule delay and request time separately. `benchmarks/verify_open_loop.py` performs exhaustive source-field and integrity readback only after the load run. Tokens come from environment variables, and outputs record the exact Git commit, dirty state, corpus SHA-256 and seed. This is a bounded Python driver (100K maximum); no Go generator is justified by current evidence.

The driver was subsequently used against a dedicated PostgreSQL 16.15 physical-storage instance. A 200 response is an API acknowledgement; crash recovery would be required to prove recovery durability. The API has no database-wait timing header, so DB wait cannot be inferred from end-to-end HTTP duration.

## Controlled local reference service

`python -m benchmarks.validate_open_loop --out <new-directory>` runs against a local threaded HTTP service with an intentional 20 ms POST delay, one span per request, 100 requests at 100/s, four persistent sender connections, and separate post-run readback. Source revision in each result: `26739cad8f2cdc40054b66cef3d43f21aee4de18`, clean. Raw requests, corpus, checksums, and readbacks are in `evidence/`. Trials 2 and 3 ran concurrently by mistake and are retained but **excluded** from comparable-trial interpretation.

| Sequential trial | Accepted / offered | Verified | POST p95 ms | Schedule delay p95 ms |
| --- | ---: | ---: | ---: | ---: |
| 1 | 100 / 100 | 100 | 25.147 | 3.113 |
| 4 | 100 / 100 | 100 | 24.476 | 3.233 |
| 5 | 100 / 100 | 100 | 22.452 | 0.722 |

The controlled service confirms that this driver separates roughly 20 ms service time from scheduling delay at 100/s. It does not calibrate AgentFabric at 10K/s or prove source/database performance.

A later reference run offered 1,000 one-span requests at 500/s, above the qualified AgentFabric 50–100 envelope/s tests. All 1,000 were sent, accepted and readback-verified. Driver peak RSS was 52.3 MB and p95 arrival delay 11.743 ms; one 1,049 ms tail outlier remains visible in the raw records. This establishes adequate driver capacity for the AgentFabric tests at 50–100/s, not an exact high-rate timing calibration. Raw evidence is preserved under `PERFORMANCE_RAW/open_loop_reference_2026-12-03_500rps/` and included in the M2 evidence manifest.

## Overload and deadline controls

At clean revision `a806b0783e44a0c4c2161f63e0b0b6d1c9ab5cf1`, a 100/s run with one sender and queue depth 10 recorded 100 scheduled, 55 sent/accepted/readback-verified and 45 unsent/missing. Its sent-request p95 scheduling delay was 222.650 ms. The bounded queue exposes dropped offers instead of silently treating them as served.

With a 5 ms client deadline against the 20 ms reference handler, all 100 requests timed out and none was acknowledged. Post-run readback nevertheless found all 100 spans visible: `unacknowledged_visible_spans=100`. Timeout is therefore an **ambiguous outcome**, and the verifier now checks every offered trace, including unsent, failed and timed-out requests. Neither local reference run proves crash durability. Raw records are under `evidence/*_v2/`.

Reproduce the unit check with `/home/ai/Documents/ChatGPT/AgentFabric/AgentFabric-Ecosystem-Research/.venv/bin/python -m unittest tests.test_open_loop_driver -v` from this worktree. The local reference test passed in this task.
