# Native observation semantic-equivalence evidence

Candidate `5c8b9bd50543d70608d79fb3255993b2f5ab819c`; accepted release unchanged. This is implementer verification, not independent acceptance.

| Invariant | Result and exact check |
| --- | --- |
| New, duplicate, conflicting, reordered, split and multi-trace exports | PASS in focused SQLite/PostgreSQL native suites and existing differential `test_native_bulk_equivalence`; partial-success headers, source hashes, first-write-wins and bounded conflict records retained. |
| Same-trace concurrency and watermark | PASS: real PostgreSQL 24 concurrent single-span exports yielded ingest sequences 1–24, watermark 24 and verified integrity. Reversed two-trace exports completed without deadlock and preserved both watermarks. |
| Cross-trace incident integrity | PASS: 60 concurrent failed-trace exports yielded 60 occurrences and exactly 50 retained evidence spans at the documented cap, with no duplicate incident row. |
| Connection metadata and provenance | PASS: durable receipts include duplicate deliveries; immediate authenticated connection view exposes latest event time. Explicit verification changes status, and a subsequent duplicate native export returns it to `receiving`. One controlled-stall test verified both trace commitments after concurrent accepted responses. |
| Projection, connector and authority overlap | PASS for bounded local concurrency: 20 native exports overlapped one intelligence projection, connector catalog import and authoritative **job admission**; final projection counted all 20 service spans, catalog remained discoverable and admitted job remained readable. Full worker execution/provider effects under the same sustained load remain BLOCKED. |
| Transaction interruption, migration and recovery | PASS in existing bulk interruption/retry tests. Populated PostgreSQL schemas from versions 16–23 upgraded to migration 24; encrypted backup/restore preserved the native connection view and existing connector, verification and trace evidence. A direct process crash during a new receipt commit was not separately exercised. |
| Tenant isolation, authenticated identity and historical evidence | PASS in applicable existing native, integrity, connector and Studio suites; new receipt lookup is by the already tenant-scoped connection ID. Original AF-A/H and GR independent probes remain BLOCKED. |

**Regression commands and results:** the focused SQLite set passed 86/86. The full SQLite Studio suite passed 492 tests with 17 skips in 313.949 s. The full PostgreSQL Studio suite passed 517 tests with five skips in 575.262 s. Later focused PostgreSQL observation/concurrency tests passed 5/5, and populated-upgrade plus encrypted recovery passed 2/2; the matching focused SQLite recovery passed 1/1. The full-suite runs preceded only additional test assertions, not production-code changes. Their raw logs are retained in the checksum package. Core/SDK/Go and original independent acceptance were not rerun in this correction checkpoint because their implementations were untouched and the release candidate has not passed sustained qualification.

**Limit:** passing functional tests does not prove durability through every crash point, provider reconciliation under concurrent external effects, or a passing 100K/40 performance envelope. No unsupported acceptance requirement is marked PASS.
