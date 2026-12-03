# M2 performance checkpoint — 2026-12-03

## Current M1 integration

- COMPLETE: rebased the isolated M2 branch onto published, CI-green M1 commit `b239110b433051bafba026319ff5d03cb44edec9` ([PR #17](https://github.com/DarshaK1Just/Agentfabric/pull/17)). Migration 18, watermark pagination, partial-success conflicts, observed incidents and provenance are inherited without edits.
- COMPLETE: adapted the harness for conflict headers and paged trace readback; added a task-owned PostgreSQL runner, optional wait sampler, bounded overload drain, rate-sweep analyzer and three passing local driver tests. Published as [draft PR #18](https://github.com/DarshaK1Just/Agentfabric/pull/18) against the M1 branch.
- WAITING: Claude's observed regression process has ended, but the founder said they will confirm the exclusive host reservation. No AgentFabric backend load starts before that confirmation. Existing reference and historical 10K evidence remain intact.

## Prior driver checkpoint

- COMPLETE: isolated `codex/m2-performance-qualification` worktree from `31f0f73e07865ed41bf5ab38115b0cd38debda7e`; no Claude worktree edits.
- COMPLETE: audited six preserved 10K trials. Their headline p95 is dominated by driver scheduling delay; POST-only p95 is 11.6–14.7 ms. All unfavorable raw evidence retained.
- COMPLETE: bounded open-loop Python driver, independent query lane, post-run verifier, unit test and five local reference runs. Sequential trials 1/4/5 each accepted and verified 100/100; concurrent trials 2/3 retained but excluded from comparable-trial conclusions. Initial driver commit `26739cad8f2cdc40054b66cef3d43f21aee4de18`.
- COMPLETE: overload and deadline controls at clean `a806b0783e44a0c4c2161f63e0b0b6d1c9ab5cf1`. One sender/queue 10 exposed 45 unsent offers; 5 ms deadlines produced 100 timeouts and 100 post-run visible spans without acknowledgements.
- BLOCKED at this prior checkpoint: AgentFabric baseline, DB profiling, backend optimization, 1K+ scale, workflow execution, independent outcomes and competitive comparison. No backend load ran while Claude's regression process and shared PostgreSQL containers were active. This prior PR blocker is resolved: M1 is published and draft M2 PR #18 exists.

Resume: wait for the founder's exclusive-window confirmation; run `benchmarks.validate_open_loop` at a rate above the intended backend sweep while recording peak driver RSS. Start a task-owned disposable PostgreSQL 16 instance on physical storage with `fsync=on` and `synchronous_commit=on`, then invoke `benchmarks.run_m2_postgres --disposable --exclusive-confirmed` for three sequential low-rate ingestion trials, post-run verification, query-only and mixed lanes. Increase offered rate only after clean accounting. Profile wait events in separate `--profile` trials and optimize only a measured bottleneck. Update draft PR #18 with exact results. Keep all raw evidence intact; do not present readback as crash-proven durability or old inline-readback p95 as backend saturation.
