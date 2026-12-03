# Acceptance run-book for M3 / M4 / evidence gaps (execute ONLY after Codex releases the host)

Gates 0-8 were satisfied remotely by CI on the heads named in STATUS.md (not on the benchmark host); they are repeated here for a local acceptance run. Gates 9-12 have not been executed. Run in this order and stop at the first failure; each step names what its failure means.
All commands run from a clean checkout of the exact commit, `AGENTFABRIC_REQUIRE_FULL=1` set (a missing prerequisite must fail, not skip), a
throwaway PostgreSQL 16 reachable through `AGENTFABRIC_TEST_DATABASE_URL`, and the results saved under `benchmarks/results/` with the commit.

| # | Gate | Command | Passes when |
|---|---|---|---|
| 0 | Revision and CI | `gh api repos/DarshaK1Just/Agentfabric/commits/<sha>/check-runs` for each head | every non-CodeRabbit check is `success`; the unittest accounting line reads `unittest accounting OK` for both Studio steps |
| 1 | CI guard unit tests | `python -m unittest tests.test_ci_check -v` | all pass (a skip or `FAILED` is rejected, a name containing "skipped" is not) |
| 2 | Core | `python -m unittest discover -s tests` | `OK`, no skips |
| 3 | Studio on SQLite | `python -m unittest discover -s studio_tests -t . -v 2>&1 \| tee studio.log; python scripts/check_unittest_result.py studio.log --exit-code ${PIPESTATUS[0]} --min-tests 400` (the CI step) | the checker prints `unittest accounting OK`: exit 0, bare `OK`, none skipped, at least 400 tests |
| 4 | Studio on PostgreSQL | same with `AGENTFABRIC_STUDIO_TEST_BACKEND=postgres` | same |
| 5 | Migrations through 23 | `studio_tests.test_native_migration` (SQLite: from 16, from a populated 17, old binary refuses newer) and `studio_tests.test_postgres.PopulatedUpgradeTests` | rows and spans preserved with watermarks, new tables present on both engines, rerun is a no-op |
| 6 | Encrypted recovery | `studio_tests.test_recovery_m3_m4` and `test_native_migration.BackupRestoreTests` on both backends | observations, invalidations, exchanges, verification evidence, plans, bindings and assurance identical after restore; PostgreSQL backup restores into SQLite |
| 7 | The five corrections | `test_intelligence.ProjectionOwnershipTests`, `.ChangeImpactCorrectnessTests`, `.AssuranceTests`; `test_connectors.ConnectorLifecycleTests`, `.ConnectorEvidenceTests`, `.EgressTests`; `test_evidence_gaps` | all pass on both engines; each was written to fail on the pre-correction behaviour |
| 8 | Isolation sweep | `studio_tests.test_isolation` | no cross-tenant read answers 200 (this caught the verification-evidence gap in CI) |
| 9 | Demonstration | `python examples/unified_reliability_demo.py` | exit 0; transcript written to a new file; the product sent no write to the business service |
| 10 | Development evaluation | `python benchmarks/intelligence_eval.py <lab>/sample --split dev --seeds 1,2,3` (clean tree) | completes without non-200 answers; read the manifest and results, **debug the harness here, it has never run** |
| 11 | Freeze, then validation | commit algorithm and contract; `--split validation` once per candidate | only to choose between frozen alternatives |
| 12 | Held-out test | `--split test --freeze-commit $(git rev-parse HEAD)` once | the opening is logged; report every number including unfavourable ones |

Stop conditions: any non-zero exit, any skipped test, a dirty tree on a claim run, a CI guard that reports anything other than OK, a result file
that already exists (never overwrite; a rerun gets a new run id), or a request from Codex to release the host.

Not covered by any gate above: logs/metrics ingestion, RCAEval (one case only, traces-only subset), real Stripe/S3, independent review.
