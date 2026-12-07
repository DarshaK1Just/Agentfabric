# Durable-storage recheck: short gate failed; stop

The founder reported more than 28 GB free and instructed continuation. Candidate production code remained `e8831edd23461fb40d3a862d8e7bf0c65c2042ba` (PR #24, migration 24), with a clean worktree. The accepted backend, Studio and Go release identities remain unchanged. This report extends the earlier `FINAL_DURABLE_STORAGE_DECISION_2026-12-07.md`; it does not erase that preflight or either historical failed 100K campaign.

## Environment and independent storage probe

The refreshed root-volume preflight found **29,181,308,928 bytes free (27.18 GiB)** on `/dev/nvme0n1p2` ext4, 38 GiB available RAM and zero swap use. The 20-second pre-run observation found **26.979 → 26.950 GiB** free and 4,612 device-busy milliseconds across 20 seconds; unrelated services remained active, including multiple databases and an AgentFabric MVP stack. The task did not stop or alter them. The user continuation was treated as the benchmark window, with background host I/O explicitly disclosed. No separate dedicated filesystem was mounted.

A disposable independent probe performed three runs of 256 synthetic 4-KiB writes with `fsync` after each write, with a 60-second cap and 20-GiB disk stop. Across 768 operations, total write+fsync p50/p95/p99/max were **3.089 / 4.232 / 5.843 / 10.425 ms**. The 2.241-second window saw 5,209 device writes and 1,870 busy milliseconds including other host I/O. The short probe did not reproduce a >500-ms storage stall and cannot rule out intermittent contention or PostgreSQL-specific write behavior. Its 3-MiB disposable test files were removed after measurement; the raw timings and script were retained.

## Three comparable corrected physical PostgreSQL 1K/40 trials

The task-owned PostgreSQL 16.15 container used the retained physical ext4 bind mount, **fsync=on, synchronous_commit=on, full_page_writes=on**, two CPU cores, 2 GiB memory, 256-MiB shared buffers and 512-MiB max WAL size. One API process used pool size 20 and the same benchmark rate-limit override. Each trial offered **1,000 genuine native OTLP envelopes at 40 requests/s, eight senders, queue 200 and five-second request timeout** from dataset SHA-256 `224a9b919149761b042ceaf76a1536beed269edb6f9922bd0671831758f70f33`. API timing logging was off; an independent 0.5-second PostgreSQL/host sampler was on. A first launch failed before any workload because the retained Docker container received a new host port; its `failure.json` is preserved. The runner then discovered the current port and used a new database/evidence directory. No historical result was overwritten.

| Trial | Request p50 / p95 / p99 / p99.9 / max, ms | Arrival p99.9, ms | WAL bytes/span | Result |
| --- | --- | ---: | ---: | --- |
| 1 | 9.425 / 18.045 / 25.396 / 31.663 / 49.460 | 4.984 | 2,723.5 | PASS short latency/accounting |
| 2 | 9.852 / 18.340 / 74.754 / 251.855 / 282.098 | 37.487 | 2,760.7 | PASS short latency/accounting |
| 3 | 13.322 / **528.026 / 581.643 / 944.527 / 950.445** | **1,763.842** | 2,795.1 | **FAIL p95/p99/p99.9 and arrival backlog** |

Every trial sent all 1,000 offers, had zero unsent, timeout, rejection, duplicate, conflict or content mismatch, and exhaustively readback-verified all **4,474 acknowledged spans**. Minimum sampled free disk was **26.527 GiB**; no resource stop occurred. Database growth was 2,380/2,302/2,347 bytes per verified span across the three trials. These short-run factors do not establish retained-volume or total infrastructure cost.

In trial 3 the 54 PostgreSQL samples contained **17 WALSync and 99 WALWrite connection-samples**, zero advisory-lock wait samples and zero completed checkpoint or checkpoint-buffer delta. Several half-second root-device samples reached 470–526 ms busy; a host I/O pressure signal rose. There were also 36 `idle in transaction` connection-samples. The sampled counts are observations, not a count of unique waits or proof of who issued competing I/O. The first offered request already took 361.764 ms; later requests reached 950.445 ms and eight senders accumulated up to 1.771 seconds of arrival delay. This links the failed request tail and backlog to WAL/device pressure without establishing whether the device, filesystem, unrelated writes, PostgreSQL commit scheduling or an interaction caused the intermittent stall. Pool/transaction timing was not separately logged in this no-API-log trial.

## Final gate and release decision

The requirement to **first pass three comparable short physical-storage trials failed**. Accordingly the unchanged 100,000-offer/40-request/s campaign was **not run**; the runner stopped on trial 3. No second implementation alternative was attempted because the new evidence does not establish an application-level root cause. Changing batching, queues, synchronous durability or architecture would be speculative. The task-owned PostgreSQL container was stopped with its state and all raw evidence retained. The original two failed 100K results remain FAIL; PR #24 is a draft candidate and must not be merged or deployed as a qualified sustained release.

The raw 41-file package is `/home/ai/Documents/ChatGPT/AgentFabric/AgentFabric-Ecosystem-Research/AgentFabric-Final-Storage-20261207.tar.gz`, SHA-256 **`fe83d9d1941ff4c0f75b325442248d3e50d2d822735b155848e9418cb0575104`**. Its internal `SHA256SUMS` was verified. It includes the dynamic-port pre-workload failure, all three short trials, sampler rows, per-request rows and independent sync-write results. Secrets, operator environment files, API/bootstrap logs and PostgreSQL state are excluded from the portable archive but retained locally where applicable.

| Requirement | Verdict |
| --- | --- |
| Independent bounded sync-write measurement | PASS as a measurement; intermittent storage cause unresolved |
| Three short corrected physical trials before 100K | **FAIL** on trial 3 |
| Exact 100K/40 and three passing repetitions | **BLOCKED** on corrected candidate; historical two runs FAIL |
| Cross-trace convoy correction and bounded native semantics | PASS in prior controlled/functional tests; not a sustained qualification |
| Control-plane starvation, lease renewal, receipt crash-point integrity, collision behavior, rollback and exact skip reasons | BLOCKED; no new qualifying concurrency/recovery campaign |
| Independent AF-A/H and GR acceptance | BLOCKED; separate reviewer required |

**Definitive engineering decision:** stop performance experimentation on this host for the current program. The exact prerequisite for further qualification is a dedicated, authorized durable filesystem or a demonstrably quiet physical-storage environment that can isolate competing I/O, plus a bounded device/PostgreSQL comparison that passes the unchanged short gate. Do not repeat the 100K workload or claim a sustainable 40-request/s envelope from two favorable short trials. The accepted release remains intact and the benchmark host is released.
