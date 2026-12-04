# Product convergence release candidate — qualification ledger

This is an unmerged, reviewable candidate. Backend PR #22 integrates M1 `b239110b433051bafba026319ff5d03cb44edec9`, M2 `d341f324a13eaa27d6ad7d914f9d61fe41eb8b25`, M3 `f6a7654778e9fa27f4df4c15d774e8afa5094c31`, M4 `a2cb0f6eb0c88c21ad6e52258643588d1343ba40` and evidence gaps `59a2c3f5c632678f14ade40f77ae0aedf4b26865`. Studio PR #7 consumes the integrated OpenAPI document through its authenticated same-origin proxy. Go Runner frozen release `ead77ac9f9a190a812c860cd714f5dbe8d41bc5e` contains the requested `0d26eed8b58c5b6d949c8e00686e9576934dc3cd`. The separate frozen AgentFabric release `ead77ac` was not edited. Exact package hashes are in the accompanying release manifest; regenerate it after any review change.

## Verification ledger

| Requirement | Current evidence | Gate |
| --- | --- | --- |
| Integrated source, migrations 17–23, contracts | Exact merge `48e15c6`; no M3/M4 API or schema edits. OpenAPI generation matched. Focused SQLite integration suite 115/115; local unified demo passed. | PR CI at `7b2bf08`: Python 3.11/3.12 each passed 524/524 SQLite and 524/524 PostgreSQL Studio tests; core 169/169 and image gate passed. Independent acceptance pending. |
| M2 persistence equivalence | Four paired baseline/optimized tests cover all-new, duplicate/conflict, split/multi-trace, multi-source digest provenance, tenant, concurrent, incident-heavy, watermark and rollback/retry paths. A disabled bulk insert failed the paired test. | SQLite and PostgreSQL tests passed in PR CI. Process kill and physical crash recovery not yet qualified. |
| Connector/intelligence/product journey | Unified local demo (genuine SDK capture and disposable provider) and new M2→M4→M3 evidence-gap test passed. Studio typed proxy/client, live connector and journey tests passed; Studio PR CI green. | Authenticated desktop/mobile browser journeys BLOCKED: local browser surface was unavailable in this chat. External provider and held-out intelligence evaluation pending. |
| Backend core and Go Runner | Backend CI `verify` on Python 3.11/3.12/3.13 passed; Go Runner `make verify` passed locally (Go race, vet and six adapter tests). | Go Runner independent GR-F01/R01/R02 acceptance pending. |
| Performance | M2 mixed 1K/50 median request p95 237.021→12.587 ms after set-based persistence, three comparable trials. Original scoped-lock regression was reverted. | Integrated load and a clean 100K campaign are BLOCKED pending an exclusive host window. |
| Recovery | Existing encrypted backup/verify/restore and migration tests passed in Studio CI. Historical `workers` digest race was traced to a live heartbeat during copy; one SQLite read snapshot plus concurrent-write refusal now pass a deterministic PostgreSQL CI test. | Integrated restored-candidate cutover drill pending; writers must be stopped for migration. |
| Independent acceptance | AF-A01–A06 and AF-H01–H06 suites are retained; no independent acceptance sign-off is claimed. | BLOCKED pending independent kit and reviewer. |

The earlier 100K/100 telemetry trial **failed**: 1,137 offers were unsent, seven requests timed out with 28 spans later visible, 448,981 acknowledged spans were verified, request p99.9 was about 595 ms and scheduling p99.9 about nine seconds. It is overload evidence, not sustainable 100/s or authoritative workflow capacity. The evidence archive is `docs/performance/evidence/m2-physical-2026-12-03.tar.gz`; SHA-256 is `a5fc28f974952734e6a680ce1099d694c0ce5d9818bb4f55ed58eb468aeed604`.

## Release verdicts

| Scope | Verdict | Reason |
| --- | --- | --- |
| Local synthetic demonstration | **QUALIFIED for a bounded developer demonstration** | Unified demo and focused integration tests pass; no public traffic or production provider. |
| Restricted customer pilot | **BLOCKED** | Browser authentication/accessibility, integrated PostgreSQL recovery and workload qualification, connector provider evidence and independent acceptance remain open. |
| Unrestricted production | **BLOCKED** | No integrated sustainable capacity, multi-replica/1,000 authoritative workflow, complete acceptance or production recovery evidence. |

No automatic merge, public deployment, purchase or production certification follows from this document.
