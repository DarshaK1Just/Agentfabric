# Final durable-storage decision — qualification blocked

**Candidate code:** `e8831edd23461fb40d3a862d8e7bf0c65c2042ba`, draft PR #24, based on diagnostic `d9019741a8adaebadbb75e0e0256a1cea7a6e830`. Accepted backend `966d5982eee3f54533d857e4d5edd5a2f9e9579f`, Studio `fbbdce4223f23cfa2ec2f8f68b340bfab1215824` and Go revisions are unchanged. PR #24's GitHub image, Studio 3.11/3.12 and verify 3.11/3.12/3.13 checks passed for the code revision when checked on 2026-12-07. The later documentation-only decision commit triggered fresh CI, which was pending at this report's publication. This is implementer CI, not independent acceptance.

## Root-cause boundary

The first correction removed cross-trace advisory-lock amplification under a controlled one-second transaction hold: three unrelated requests fell from 1,008–1,016 ms to 16–22 ms. Three paired 1K/40 comparisons accounted for every offer and readback-verified all 4,474 acknowledged spans in each trial. This proves the scoped observation transaction has value for that mechanism.

The corrected architecture still produced a separate 1K/40 trial with request p99 **491.798 ms** and p99.9 **626.828 ms**. Its sampler recorded zero advisory waits, seven `WALSync`, 21 `WALWrite`, one `DataFileExtend` and two relation-extension wait samples; the physical root device was busy for 279–467 ms in the worst half-second samples. Advancing checkpoint write buffers and competing host I/O were observed, but the available measurements cannot apportion latency among device, filesystem, competing I/O, PostgreSQL commit frequency, WAL configuration and data-file extension. The application-level cross-trace convoy is resolved; the remaining *physical-storage cause is not conclusively isolated*. No evidence supports a second application architecture change, queue enlargement, or altered durability settings.

## New preflight and stopping condition

The 2026-12-07 host preflight found `/dev/nvme0n1p2` mounted as ext4 at `/`, with **17.320 GiB free**, below the fixed **20 GiB stable** minimum. A separate 10-second read-only sample saw free space fall from 18,726,064,128 to 18,695,622,656 bytes while the device completed 283 writes; 18 unrelated/other task containers were active at the later snapshot. The only other large local device was unmounted NTFS and was not designated as an authorized PostgreSQL volume. The earlier benchmark window had been released; a new exclusive window was not confirmed at this checkpoint. Task-owned PostgreSQL remained stopped. No new disposable storage probe, short AgentFabric trial or 100K campaign was started. Raw preflight: `/home/ai/Documents/ChatGPT/AgentFabric/AgentFabric-Ecosystem-Research/PERFORMANCE_RAW/final_storage_20261207/preflight.json`, SHA-256 `1df678510ba8c4752e6495c0006bfeee80404bd4312c11bd01366d514df808dc`.

The precise prerequisite is a newly confirmed exclusive host window **and** an authorized durable ext4/XFS or equivalent filesystem with at least 20 GiB *stable* free space after retaining all historical evidence, plus adequate memory. A bounded independent sync-write latency probe on that volume, followed by three comparable short physical PostgreSQL trials, must precede any unchanged 100K/40 attempt. If storage tails still miss the target there, stop and classify the device/filesystem/host I/O behavior before evaluating a second code alternative. No second architecture alternative was implemented in this checkpoint.

## Correctness and economics status

The prior full SQLite suite passed 492 tests (17 skipped); PostgreSQL passed 517 (five skipped). Focused concurrent trace/incident/projection/connector/job-admission, migration and encrypted-restore checks passed. The historical logs list skip counts but not per-test skip reasons. Source decorators identify prerequisites for PostgreSQL, Docker/runner image, MinIO and optional dependencies; **the exact 17/five skipped-test identities and reasons are not reconstructable from those dot-mode logs**, so that requirement is BLOCKED pending a verbose replay in a qualified window. Sustained control-plane fairness, lease renewal, receipt crash-point publication, adversarial advisory-hash collision handling, full worker/provider overlap and supported rollback have not been established on this candidate. The receipt table adds one row per nonempty valid export (3.456 million rows/day at 40 requests/s); no native retention policy is qualified. The short-run database growth of 2,281–2,349 bytes and WAL of 2,819–3,099 bytes per verified span cannot price retained storage or recovery. Independent AF-A/H and GR acceptance remains separate.

| Requirement | Verdict | Evidence or missing prerequisite |
| --- | --- | --- |
| Cross-trace convoy removal under controlled hold | PASS | Three paired hold repetitions; `PERFORMANCE_CORRECTION_REPORT.md` |
| Bounded native semantic equivalence | PASS | `SEMANTIC_EQUIVALENCE_REPORT.md`; local SQLite/PostgreSQL tests |
| Candidate code CI | PASS; final documentation-head CI pending | GitHub image, Studio and verify matrices passed on `e8831edd` |
| Remaining storage root cause conclusively isolated | BLOCKED | Dedicated durable volume and exclusive comparison unavailable |
| Three passing short physical-storage trials | FAIL on existing corrected evidence; new comparison BLOCKED | Third no-log trial missed p99/p99.9; no qualified new volume |
| Exact 100K/40, three comparable passes | FAIL on two historical runs; candidate BLOCKED | 20 GiB preflight and passing short trials absent |
| Sustained control-plane/lease fairness and full authority overlap | BLOCKED | No qualified sustained run |
| Exact skipped-test reasons, receipt crash point, rollback, retention economics | BLOCKED | Verbose replay and focused recovery/retention qualification absent |
| Independent AF-A/H and GR acceptance | BLOCKED | Separate authorized reviewer required |

**Release decision:** retain the accepted release and PR #24 as a draft candidate. Do not merge, deploy or claim the 100K/40 operating envelope. Local demonstration of the candidate's bounded semantics is supported; restricted customer pilot, unrestricted production and hyperscale claims for this correction remain BLOCKED. The task-owned benchmark host is released; all previous failed evidence and the checksummed 130-file correction archive remain preserved. This program stops here until the explicit infrastructure prerequisites are met.
