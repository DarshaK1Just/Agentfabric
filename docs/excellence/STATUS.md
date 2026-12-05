# Excellence qualification checkpoint

Branch `codex/agentfabric-excellence-qualification` was created in `/home/ai/.codex/worktrees/agentfabric-excellence-qualification/AgentFabric` from clean corrective backend `966d5982eee3f54533d857e4d5edd5a2f9e9579f`. Accepted Studio and Go revisions, the frozen release and both sealed V1 evidence archives remain unchanged. The original 100K/40 failure remains FAIL. The historical 18.8× M2 result retains its own workload and revision.

## Completed in this checkpoint

- Read the actual release manifest, final qualification, corrective report, requirement matrix, README, architecture and prior raw evidence summary. Verified the current PR #22 and Studio PR #7 heads still match the accepted corrective identities.
- Added opt-in per-request UTC/monotonic driver and API timings, PostgreSQL pool/transaction/SQL timing, and a bounded host/PostgreSQL sampler. `docs/excellence/DIAGNOSTIC_PROTOCOL.md` defines the intended one controlled campaign and guardrails. No heavy benchmark has run on this branch.
- `tests.test_open_loop_driver` and `studio_tests.test_diagnostics` passed six focused tests in the research virtual environment. A local SQLite API probe emitted four diagnostic rows. Low-load task-owned PostgreSQL smokes validated the sampler, API request-ID join, checkout ping, SQL counts, transaction, advisory-lock and commit stages; see `DIAGNOSTIC_VALIDATION.md`. No sustained load was run.
- `SCORECARD.md` records existing PASS/FAIL/BLOCKED evidence without ratings. `CUSTOMER_VALIDATION.md` is a founder protocol, not customer evidence. The README and requirement matrix now point to the corrective runtime change without altering historical raw results.
- A low-load read-only HTTP recovery replay on the exact accepted backend passed three task-owned PostgreSQL restarts after independent readiness. First trace and integrity GETs returned 200 with matching payload hashes; see `RECOVERY_HTTP_RECHECK.md`. This does not qualify in-flight writes or uncertain external effects. Task-owned services were stopped.

## Resume sequence

1. Confirm a fresh exclusive heavy benchmark window. The founder's latest reply says they will confirm; **confirmation has not arrived**. Do not start the task-owned PostgreSQL container or load until it does.
2. Preflight free disk, available RAM, swap-in/out, CPU/I/O pressure and competing processes. The later read-only preflight found 14.10 GiB free disk with a 0.14 GiB decline over 30 seconds and nearly exhausted swap. `HOST_PREFLIGHT_2026-12-05.md` marks sustained load BLOCKED until stable, authorized local durable capacity is available; do not treat the early 16 GiB snapshot as current.
3. In a disposable task-owned PostgreSQL schema, run a small diagnostic smoke to prove request-ID joins and pool/lock/commit stage coverage. Preserve logs and checksum them.
4. Run one 100K/40 native OTLP diagnostic under `DIAGNOSTIC_PROTOCOL.md`; the prior 100K corpus and verifier are reused. Preserve every offer, timeout, failed response, host and database sample. Stop if disk <12 GiB, available memory <8 GiB, sampler fails or task-owned PG data exceeds its bounded budget.
5. Profile synchronized stalls. Make no optimization without causal evidence. If a bottleneck is proven, use at most two bounded correction cycles, with equivalence tests and comparable before/after measurements. If not, retain FAIL and stop performance work.
6. Independently route original AF-A/H and GR probes to a separate reviewer, and seek genuine external provider, dataset and customer evidence under separate authorization. None of those can be called PASS from implementer tests.

No deployment, public merge, customer contact, purchase or unsupported scale claim is authorized by this checkpoint.
