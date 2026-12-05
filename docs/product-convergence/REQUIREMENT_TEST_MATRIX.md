# Requirement to evidence matrix

Historical V1 evidence is revision-bound to accepted runtime backend PR #22 `3ead4b1` and accepted Studio PR #7 `834bdc4`. The final corrective backend `966d598` also changes PostgreSQL pool checkout behavior, and final Studio `fbbdce4` fixes formatting and pins that backend. See `FINAL_V1_QUALIFICATION.md`, `FINAL_CORRECTIVE_RELEASE.md` and the final package manifest for exact scope. The excellence branch adds opt-in diagnostics but is not a qualified release. A test written by the implementer is not independent acceptance.

| Requirement | Direct check | Status |
| --- | --- | --- |
| Native OTLP, provenance, watermarks, partial success, tenant isolation | Existing native telemetry/incident suites plus `studio_tests/test_native_bulk_equivalence.py` paired baseline vs optimized path | SQLite and PostgreSQL PR CI PASS |
| M2 transaction interruption and restart | Paired forced exception after bulk writes; task-owned PostgreSQL restart of 503,298-span database, 50 trace hashes/integrity checks; terminated open transaction; corrective pool checkout regression; three read-only HTTP replays on exact corrective candidate | PR CI PASS; bounded disposable restart/rollback, first pooled DB read and first HTTP trace/integrity GET after readiness PASS; in-flight write, external effect and full crash recovery BLOCKED |
| Connector authority, durable pull and provider identity | Existing `studio_tests/test_connectors.py` and unified demo; Studio live connector test | SQLite PASS; external provider acceptance BLOCKED |
| Projection ownership, gap planning, bound verification | Existing intelligence/evidence-gap suites and `studio_tests/test_converged_journey.py` | SQLite and PostgreSQL PR CI PASS |
| Studio authenticated proxy and customer journey | Existing Studio CI plus Chrome/Playwright desktop/mobile screenshots, 401, wrong password, connection, investigation, binding, approval/execution, verified outcome, missing trace; mobile overflow correction | Local synthetic browser PASS; viewer denial and broad accessibility audit BLOCKED |
| AF-A01 commitments | `studio_tests/test_telemetry_integrity.py` | Implementer regression retained; original negative probe BLOCKED |
| AF-A02 evaluation/release digests | `studio_tests/test_assurance_corrections.py` | Implementer regression retained; original negative probe BLOCKED |
| AF-A03 tenant-scoped provider authority | `studio_tests/test_hypotheses.py`, scoped provider/credential tests | Implementer regression retained; original cross-tenant kit BLOCKED |
| AF-A04/A05 insufficient and informational evidence | `studio_tests/test_assurance_corrections.py` | Implementer regression retained; original negative probes BLOCKED |
| AF-A06 immutable retry identity | `studio_tests/test_telemetry_integrity.py` | Implementer regression retained; original negative probe BLOCKED |
| AF-H01/H02 authorization and reconciliation | `studio_tests/test_hypotheses.py`, `test_dispatch.py`; new deterministic zero-window skew test | 20 targeted local tests PASS; original negative probes BLOCKED |
| AF-H03/H04 late attempt and release integrity | `studio_tests/test_hypotheses.py` and release checks | Implementer regression retained; original negative probes BLOCKED |
| AF-H05/H06 reproduction provenance and quotas | `studio_tests/test_hypotheses.py` | Implementer regression retained; original negative probes BLOCKED |
| GR-F01/R01/R02 | Frozen Go Runner `make verify`, `reports/unified/ACCEPTANCE_MATRIX.md` | Go race/vet/adapter PASS; original independent probes BLOCKED |
| Integrated PostgreSQL, migration, recovery | Backend PR CI Studio Python 3.11/3.12 PostgreSQL matrix, existing backup tests, deterministic source-change rollback; encrypted backup verified and restored into separate empty PostgreSQL candidate | 524/524 SQLite and 524/524 PostgreSQL on each Python version PASS; bounded restored-candidate cutover PASS; uncertain external-effect replay BLOCKED |
| Short integrated ingestion, query and mixed load | Three 1K trials each on physical PostgreSQL with independent query and exhaustive readback | PASS at 40/s per lane; exact latency and host conditions in final report |
| Clean 100K integrated telemetry | 100K/40 raw per-offer records, readback, WAL/storage/CPU, retained query and tenant/visibility probes | FAIL: 72 unsent, eight uncertain timeouts, 32 unacknowledged visible spans; all 453,144 acknowledged spans verified |
| 1,000 overlapping authoritative workflows and 25% cost-per-verified-success | Separate execution and equivalent-quality comparative campaigns | BLOCKED; no telemetry-to-workflow inference |
| Intelligence held-out, abstention and competent baseline | Frozen tenant-disjoint synthetic development/test splits, three seeds each; first-error-span baseline; sealed raw results | Synthetic PASS with limits: root-cause equal to baseline, category 63.59–65.00%, zero abstentions; genuine RCAEval traces subset BLOCKED |

See `docs/assurance-corrections.md`, `docs/hypothesis-results.md`, and Go Runner `CODEX_QA_HANDOFF.md` for exact independent reproducers and historical limitations. No AF-A, AF-H or GR item is labelled independently accepted here.
