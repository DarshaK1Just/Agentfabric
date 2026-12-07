# S01 implementation ledger

Base: 0bc708199657ab91d065edc7ff058562e8e66ea3. Implementation branch: feat/s01-durable-local-runtime.

- Inventory verified: eight tracked docs/images; no public runtime or baseline test suite.
- Separate local prototype path is not available in this workspace. No claim of repairing that revision.
- Scope choice: implement the published S01 contracts first; S02–S08 remain planned.
- Design choice: stdlib Python and DELETE/EXTRA SQLite with exclusive POSIX ownership. Checkpoint validation scans the prefix; no speedup claim.
- Pre-flight: reducer and store share canonical JSON/state definitions; runtime consumes store atomic transitions; CLI and acceptance tests consume public Runtime API.
- Baseline: no tests exist at the base SHA; there is no executable baseline to call passing.
- Tasks 1–3 implemented: strict contracts/reducer, transactional journal and local Runtime. Initial tests failed on missing modules; implemented behavior now passes core verification.
- Task 4 implemented by an independent test author: 18 adversarial tests and 13 real-process crash tests with an independent non-deduplicating provider ledger.
- Core verification: `python -m unittest tests.test_contracts tests.test_storage tests.test_runtime tests.test_adversarial tests.test_crashes -v` → 86 tests, OK before delivery-tooling integration.
- Ruling: failed/not_applied reconciliation requires a null result, preventing silently discarded result payloads. Test fixtures now match this explicit contract.
- Ruling: child close() may detach its inherited descriptor; all operational commands reject post-fork use and parent ownership remains protected. Verified by both parent and child competing-open probes.
- Ruling: internal snapshots/journal envelopes may aggregate multiple independently bounded public values. Strict JSON and internal depth bounds still apply.
- Task 5 developer commands/demo/benchmark and final clean-revision review remain in progress at this entry.
- Developer delivery committed at d848a9e: full suite 101 tests, offline CLI, real SIGKILL demo, raw-sample benchmark, pinned CI actions and optional build tools.
- Independent review reproduced three defects after that initial green suite: mutable reconciliation can corrupt history/projection consistency; surrogate strings can lose JSON keys; an idle fork child can retain an owner lock after parent close.
- Final corrections: detach public resolution values and each event payload before commit; reject non-scalar Unicode; synchronize owner descriptor lifecycle with fork hooks and auto-detach child descriptors. Three regression tests were observed failing before corrections and pass afterward.
- Ruling: automatic fork cleanup strengthens the earlier explicit-child-close rule, avoiding stale ownership without requiring child cooperation. It preserves parent exclusion and never calls SQLite in a fork hook.
- Corrected source committed at 730b9fe82e8cc0fa483f8c9f81620481549b02b9; author clean-source verification passed 104 tests and compileall.
- Independent final review in a separate clean checkout: 104 tests passed on Python 3.12.14 without pip and Python 3.13.5; demo, offline build/install and focused regressions passed. No unresolved critical/important finding identified in S01 scope.
- Retained benchmark at clean 730b9fe: 3x100 sequential samples, 10 warmups/repetition, seed1729, 300 successes and zero measurement errors; ext4 workspace filesystem, DELETE/EXTRA SQLite. Raw samples/metadata and original verification logs retained in docs/reports/evidence/s01-2026-11-28.
- S01 source/acceptance complete; final publication is a feature branch and draft PR, leaving the target platform stages planned.
- Publication blocked by automatic approval review: the attempted feature-branch push was rejected because explicit authorization for public publication was not established. No alternative write route was attempted. GitHub branch inventory was checked afterward and still contains only the original main branch. The reviewed source and evidence are preserved locally for a downloadable review package; explicit approval is required before public push/draft PR creation.
