# PostgreSQL observation correction: measured partial improvement

**Candidate source:** `5c8b9bd50543d70608d79fb3255993b2f5ab819c` (production correction introduced at `c5f51f4dd27ccdb000eca6820f2f7ba1c31e5533`). **Baseline source:** `d9019741a8adaebadbb75e0e0256a1cea7a6e830`. The accepted release `966d5982eee3f54533d857e4d5edd5a2f9e9579f` is unchanged. This is alternative 1 of at most 2; it is not a passing sustained release.

The correction keeps the exclusive global control-plane advisory lock and gives native OTLP transactions a shared barrier on the **same** key. It locks all touched traces and incident fingerprints in sorted order. An append-only receipt committed with each nonempty export supplies immediate connection `last_event_at` without rewriting one connection row per request; the status row changes only when entering `receiving`. Record serialization and hashes are computed before the transaction. PostgreSQL synchronous commit, fsync, WAL, evidence commitments and the per-request durable acknowledgement remain in place. `TRANSACTION_ARCHITECTURE.md` maps shared invariants and ordering.

## Controlled lock-stall comparison

A test-only one-second hold inside one native telemetry transaction used separate, disposable PostgreSQL schemas on the same physical device. A second request wrote a different trace through the same connection. The unchanged baseline's second request took **1,015.731 / 1,008.166 / 1,010.258 ms**; the correction took **22.295 / 16.051 / 15.971 ms**. Both requests returned accepted acknowledgements and both traces passed independent integrity readback in every repetition. This demonstrates removal of the measured *cross-trace advisory/connection-row convoy* under the injected hold. The hold was in application code, not a simulated physical WAL flush; it cannot establish the 100K tail target.

## Three paired physical-storage 1K/40 trials, API timing enabled

Each trial offered 1,000 native OTLP envelopes at 40 requests/s with eight senders, queue 200, a five-second timeout, one API process and a task-owned PostgreSQL 16.15 container with fsync/synchronous_commit/full_page_writes on. The same corpus SHA-256 `224a9b919149761b042ceaf76a1536beed269edb6f9922bd0671831758f70f33` supplied 4,474 spans per trial. All six complete trials sent every offer with zero timeout, rejection, conflict or mismatch; all 4,474 spans per trial were readback-verified. A first baseline trial from an earlier wrapper attempt is preserved separately: its driver finished but resource JSON serialization failed before post-run verification, so it is not counted as a complete pair.

| Trial | Baseline request p95 / p99 / p99.9 ms | Corrected request p95 / p99 / p99.9 ms | Baseline / corrected arrival p99.9 ms |
| --- | --- | --- | --- |
| 1 | 15.398 / 21.950 / 39.622 | 15.757 / 22.989 / 33.926 | 3.276 / 3.109 |
| 2 | 14.316 / 20.726 / 37.580 | 16.056 / 20.001 / 24.949 | 2.012 / 1.813 |
| 3 | 38.391 / 433.899 / 500.559 | 16.146 / 20.703 / 40.360 | 301.254 / 1.807 |

The third baseline trial stalled; its sampler found 17 advisory-wait connection samples. The paired corrected trial had none. At ordinary low-load p95, the correction adds roughly 0.4–1.7 ms in the first two pairs, so it is not a uniform latency improvement. Baseline database bytes per verified span were 2,340/2,298/2,325; corrected were 2,349/2,281/2,307. Baseline cluster WAL bytes per verified span were 3,158/3,004/2,852; corrected were 3,099/2,827/2,819. These short-run counters do not establish retained-history or long-run amplification.

## Diagnostic overhead and remaining storage tail

Three additional corrected 1K/40 trials disabled API timing logs while keeping the independent sampler: request p95 **15.118 / 15.067 / 40.121 ms**, p99 **20.489 / 20.338 / 491.798 ms**, p99.9 **26.109 / 24.778 / 626.828 ms**. All offers and 4,474 spans per trial were accounted for and verified. The first two log-off p95 values were about 0.6–1.0 ms below corresponding log-on runs; the third was dominated by a storage stall, so a stable diagnostic overhead cannot be assigned from these temporal pairs.

During that third log-off trial, the sampler recorded **zero advisory-wait samples**, but seven `WALSync`, 21 `WALWrite`, one `DataFileExtend` and two relation-extension wait samples. Around the worst 651.294-ms request, PostgreSQL showed one WAL sync waiter and multiple WAL-write waiters; the root device was busy for 279–467 ms per 500-ms sample, and host I/O pressure rose. Checkpoint write buffers were advancing, but counters alone do not isolate checkpoint causality. The correction removes the global advisory amplification but does **not** make the shared physical storage meet p99 ≤150 ms and p99.9 ≤500 ms in all short trials. No second architecture or durability change was introduced to hide this result.

**Decision:** the mechanism correction is real under a controlled cross-trace hold and retains bounded correctness, but it is not accepted as a sustained performance fix. Do not integrate it into the release or claim a new operating rate. The exact 100K/40 rerun is withheld under `SUSTAINED_QUALIFICATION.md`.
