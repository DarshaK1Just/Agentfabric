# M2 performance checkpoint — 2026-12-03

- COMPLETE: isolated `codex/m2-performance-qualification` worktree from `31f0f73e07865ed41bf5ab38115b0cd38debda7e`; no Claude worktree edits.
- COMPLETE: audited six preserved 10K trials. Their headline p95 is dominated by driver scheduling delay; POST-only p95 is 11.6–14.7 ms. All unfavorable raw evidence retained.
- COMPLETE: bounded open-loop Python driver, independent query lane, post-run verifier, unit test and five local reference runs. Sequential trials 1/4/5 each accepted and verified 100/100; concurrent trials 2/3 retained but excluded from comparable-trial conclusions. Initial driver commit `26739cad8f2cdc40054b66cef3d43f21aee4de18`.
- COMPLETE: overload and deadline controls at clean `a806b0783e44a0c4c2161f63e0b0b6d1c9ab5cf1`. One sender/queue 10 exposed 45 unsent offers; 5 ms deadlines produced 100 timeouts and 100 post-run visible spans without acknowledgements.
- BLOCKED: AgentFabric baseline, DB profiling, backend optimization, 1K+ scale, workflow execution, independent outcomes, competitive comparison and PR. No backend load ran while Claude's regression process and shared PostgreSQL containers were active.

Resume: arrange an exclusive measurement window with Claude; start a disposable local PostgreSQL instance on known physical storage, then run three sequential 100-envelope corrected-driver trials and post-run verifier. Supply an environment JSON with PostgreSQL settings, durability, API/worker/pool/rate limits and competing workloads. Establish query-only and mixed-load lanes before 1K/10K. Keep reference evidence and the original research `RAW_RESULTS` intact. Do not present HTTP acknowledgements as crash-proven durability or old inline-readback p95 as backend saturation.
