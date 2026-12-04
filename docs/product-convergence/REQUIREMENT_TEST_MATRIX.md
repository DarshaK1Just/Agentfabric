# Requirement to evidence matrix

Evidence is revision-bound to backend PR #22 and Studio PR #7; see `RELEASE_CANDIDATE.md` for exact parent revisions. A test written by the implementer is not independent acceptance.

| Requirement | Direct check | Status |
| --- | --- | --- |
| Native OTLP, provenance, watermarks, partial success, tenant isolation | Existing native telemetry/incident suites plus `studio_tests/test_native_bulk_equivalence.py` paired baseline vs optimized path | SQLite and PostgreSQL PR CI PASS |
| M2 transaction interruption and restart | Paired forced exception after bulk writes; new client restart and retry; incident/readback comparison | SQLite and PostgreSQL PR CI PASS; physical crash recovery BLOCKED |
| Connector authority, durable pull and provider identity | Existing `studio_tests/test_connectors.py` and unified demo; Studio live connector test | SQLite PASS; external provider acceptance BLOCKED |
| Projection ownership, gap planning, bound verification | Existing intelligence/evidence-gap suites and `studio_tests/test_converged_journey.py` | SQLite and PostgreSQL PR CI PASS |
| Studio authenticated proxy and customer journey | Studio `proxy.test.ts`, `live-contract.test.ts`, `live-ecosystem-connectors.test.tsx`, `investigate-journey.test.tsx`; Studio CI | Automated PASS, 59/59 local; desktop/mobile browser BLOCKED (browser surface unavailable) |
| AF-A01 commitments | `studio_tests/test_telemetry_integrity.py` | Implementer regression retained; original negative probe BLOCKED |
| AF-A02 evaluation/release digests | `studio_tests/test_assurance_corrections.py` | Implementer regression retained; original negative probe BLOCKED |
| AF-A03 tenant-scoped provider authority | `studio_tests/test_hypotheses.py`, scoped provider/credential tests | Implementer regression retained; original cross-tenant kit BLOCKED |
| AF-A04/A05 insufficient and informational evidence | `studio_tests/test_assurance_corrections.py` | Implementer regression retained; original negative probes BLOCKED |
| AF-A06 immutable retry identity | `studio_tests/test_telemetry_integrity.py` | Implementer regression retained; original negative probe BLOCKED |
| AF-H01/H02 authorization and reconciliation | `studio_tests/test_hypotheses.py`, `test_dispatch.py`; new deterministic zero-window skew test | 20 targeted local tests PASS; original negative probes BLOCKED |
| AF-H03/H04 late attempt and release integrity | `studio_tests/test_hypotheses.py` and release checks | Implementer regression retained; original negative probes BLOCKED |
| AF-H05/H06 reproduction provenance and quotas | `studio_tests/test_hypotheses.py` | Implementer regression retained; original negative probes BLOCKED |
| GR-F01/R01/R02 | Frozen Go Runner `make verify`, `reports/unified/ACCEPTANCE_MATRIX.md` | Go race/vet/adapter PASS; original independent probes BLOCKED |
| Integrated PostgreSQL, migration, recovery | Backend PR CI Studio Python 3.11/3.12 PostgreSQL matrix, existing backup tests, deterministic source-change rollback test | 524/524 SQLite and 524/524 PostgreSQL on each Python version PASS; full restored-candidate drill BLOCKED |
| Clean 100K integrated telemetry and mixed load | Preserved M2 raw archive and future exclusive-window campaign | BLOCKED pending quiet host and resource preflight |
| 1,000 overlapping authoritative workflows and 25% cost-per-verified-success | Separate execution and equivalent-quality comparative campaigns | BLOCKED; no telemetry-to-workflow inference |
| Intelligence held-out, abstention and competent baseline | `docs/intelligence-qualification-campaign.md` frozen evaluation contract | BLOCKED pending exclusive host and dataset permission |

See `docs/assurance-corrections.md`, `docs/hypothesis-results.md`, and Go Runner `CODEX_QA_HANDOFF.md` for exact independent reproducers and historical limitations. No AF-A, AF-H or GR item is labelled independently accepted here.
