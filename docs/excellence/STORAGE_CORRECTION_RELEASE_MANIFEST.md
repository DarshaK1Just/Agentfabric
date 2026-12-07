# Storage correction candidate — not a qualified release

**Dedicated-host handoff:** `DEDICATED_STORAGE_HANDOFF_2026-12-07.md` records the portable qualification package and BLOCKED release decision. No additional shared-host performance campaign was run.

**Latest measurement:** `FINAL_STORAGE_RECHECK_2026-12-07.md` records a failed third corrected physical-storage 1K/40 trial after disk headroom was restored. The exact 100K/40 gate remains BLOCKED on this candidate. The draft PR and accepted release are unchanged.

**Final disposition:** see `FINAL_DURABLE_STORAGE_DECISION_2026-12-07.md`. Candidate-code CI passed at `e8831edd`; later documentation-head CI was pending at publication. Storage qualification and sustained 100K/40 remain BLOCKED for this candidate. No release promotion occurred.

| Component | Exact identity | Status |
| --- | --- | --- |
| Accepted backend | `966d5982eee3f54533d857e4d5edd5a2f9e9579f` | Unchanged release identity |
| Accepted Studio | `fbbdce4223f23cfa2ec2f8f68b340bfab1215824` | Unchanged |
| Go assembly / Runner source | `ead77ac9f9a190a812c860cd714f5dbe8d41bc5e` / `0d26eed8b58c5b6d949c8e00686e9576934dc3cd` | Unchanged |
| Diagnostic baseline | `d9019741a8adaebadbb75e0e0256a1cea7a6e830` | Preserved |
| Correction implementation / test checkpoint | `c5f51f4dd27ccdb000eca6820f2f7ba1c31e5533` / `5c8b9bd50543d70608d79fb3255993b2f5ab819c` | Separate candidate; not integrated |

The correction adds PostgreSQL migration 24. It is available on `codex/agentfabric-storage-correction` for review, but **must not be deployed as the accepted release**: no corrected 100K/40 trial has passed and one corrected 1K/40 physical-storage trial failed p99/p99.9 targets. Do not infer Go binary identity from the assembly commit; no Go binary was rebuilt in this checkpoint.

The portable raw-evidence package is `/home/ai/Documents/ChatGPT/AgentFabric/AgentFabric-Ecosystem-Research/AgentFabric-Storage-Correction-20261205.tar.gz`, SHA-256 `adbbea98cdaf2b5934f1141927f9a28006f6de7fc5246cc47518ae89948c0318`. Its internal 130-file `SHA256SUMS` was verified after packaging. The original two failed 100K archives and this task's full disposable PostgreSQL state remain in their original research locations. Secrets, operator environment files, live PostgreSQL data, bootstrap logs, API logs and generated database files are excluded from the portable archive; the raw directory remains retained locally.

## Requirement-to-test decision

| Requirement | Verdict | Evidence and limit |
| --- | --- | --- |
| Shared control-plane invariants and durable per-request acknowledgement | PASS in bounded tests | `TRANSACTION_ARCHITECTURE.md`; PostgreSQL concurrency, migration and recovery tests; not independent certification |
| Native equivalence, provenance, watermark, incident, partial success and tenant scope | PASS in bounded tests | `SEMANTIC_EQUIVALENCE_REPORT.md`; full SQLite 492 and PostgreSQL 517 tests, focused concurrency tests |
| Removal of cross-trace advisory convoy under controlled hold | PASS for injected hold | `PERFORMANCE_CORRECTION_REPORT.md`; three independent repetitions |
| Exact sustained 100K/40 acceptance | FAIL on historical release; corrected candidate BLOCKED | `SUSTAINED_QUALIFICATION.md`; corrected short trial misses p99/p99.9, disk below preflight |
| Corrected higher-rate, multi-replica and mixed authoritative load | BLOCKED | No passing 100K/40 envelope; no extrapolation |
| Independent AF-A/H and GR acceptance; external provider/security review | BLOCKED | Separate reviewer and external resources required |

**Decision:** preserve the accepted release and the candidate separately. Local disposable testing of the candidate is supported; restricted customer pilot, unrestricted production and hyperscale deployment of this correction are **BLOCKED**. The accepted release retains its own previously documented operating restrictions. No merge, deployment or release promotion occurred.
