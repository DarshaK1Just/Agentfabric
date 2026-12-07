# End-to-end HTTP read after PostgreSQL restart

**Candidate under test:** exact accepted corrective backend `966d5982eee3f54533d857e4d5edd5a2f9e9579f`, not the instrumentation branch. Only the task-owned `af-rc-v1-pg-20261204` PostgreSQL container and a temporary loopback API on port 8892 were used; both were stopped afterward. The historical raw 100K database and its acknowledged spans were preserved. No writer or external business effect was active.

The previous V1 drill had one HTTP `Connection reset by peer` after restart. In this focused replay a persistent `httpx.Client` first read one acknowledged native trace and its integrity endpoint. For each of three repetitions, PostgreSQL restarted, an independent direct SQL `SELECT 1` confirmed readiness, and the **first** subsequent API trace GET and integrity GET were checked without a client retry. Every request returned 200; the trace payload hash matched its pre-restart value and `integrity_verified` remained true.

| Round | Database ready after restart | First trace GET | First integrity GET | Payload hash | Restart to verified HTTP read |
| --- | ---: | ---: | ---: | --- | ---: |
| 1 | 586.362 ms | 200 | 200 | Match | 621.857 ms |
| 2 | 505.608 ms | 200 | 200 | Match | 542.180 ms |
| 3 | 530.247 ms | 200 | 200 | Match | 549.627 ms |

Raw results: `/home/ai/Documents/ChatGPT/AgentFabric/AgentFabric-Ecosystem-Research/PERFORMANCE_RAW/excellence_20261205/recovery_http_replay_candidate.json`, SHA-256 `d4d11bea053ee63a3af24201bcc2f0faba18df8d8f6feea7397e2e51f65dd21d`. A first separate replay on the instrumented branch also passed once, but it is not used to qualify the accepted candidate.

**Verdict:** PASS for this bounded post-readiness, read-only HTTP restart path on one disposable host. This closes the specific observed first-read symptom for the tested sequence, while preserving the original unfavorable reset. The measured 0.54–0.62 s is a sample, not a contractual RTO. RPO was zero for the sampled previously acknowledged trace only. A restart during in-flight writes, uncertain external-effect reconciliation, whole-database crash durability, cross-host cutover and an operational RTO/RPO commitment remain **BLOCKED** pending dedicated fault campaigns and independent review. No consequential operation was automatically retried.
