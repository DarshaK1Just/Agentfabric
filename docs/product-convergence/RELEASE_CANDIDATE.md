# Product convergence release candidate — qualification ledger

This is an unmerged, reviewable candidate. Backend PR #22 integrates M1 `b239110b433051bafba026319ff5d03cb44edec9`, M2 `d341f324a13eaa27d6ad7d914f9d61fe41eb8b25`, M3 `f6a7654778e9fa27f4df4c15d774e8afa5094c31`, M4 `a2cb0f6eb0c88c21ad6e52258643588d1343ba40` and evidence gaps `59a2c3f5c632678f14ade40f77ae0aedf4b26865`. Studio PR #7 consumes the integrated OpenAPI document through its authenticated same-origin proxy. Go Runner frozen release `ead77ac9f9a190a812c860cd714f5dbe8d41bc5e` contains the requested `0d26eed8b58c5b6d949c8e00686e9576934dc3cd`. The separate frozen AgentFabric release `ead77ac` was not edited. Exact package hashes are in the accompanying release manifest; regenerate it after any review change.

**Final V1 gate:** `FINAL_V1_QUALIFICATION.md` is authoritative for the completed finite campaign and exact newer source heads. The ledger below preserves the earlier integration checkpoint and historical failure rather than replacing its evidence.

## Verification ledger

| Requirement | Current evidence | Gate |
| --- | --- | --- |
| Integrated source, migrations 17–23, contracts | Exact merge `48e15c6`; no M3/M4 API or schema edits. OpenAPI generation matched. Focused SQLite integration suite 115/115; local unified demo passed. | PR CI at `7b2bf08`: Python 3.11/3.12 each passed 524/524 SQLite and 524/524 PostgreSQL Studio tests; core 169/169 and image gate passed. Independent acceptance pending. |
| M2 persistence equivalence | Four paired baseline/optimized tests cover all-new, duplicate/conflict, split/multi-trace, multi-source digest provenance, tenant, concurrent, incident-heavy, watermark and rollback/retry paths. A disabled bulk insert failed the paired test. | SQLite and PostgreSQL tests passed in PR CI. Process kill and physical crash recovery not yet qualified. |
| Connector/intelligence/product journey | Unified local demo (genuine SDK capture and disposable provider), Studio typed proxy/client and journey tests; later Chrome desktop/mobile browser evidence and frozen synthetic held-out evaluation in final report. | Local synthetic browser PASS after mobile wrapping fix; genuine external-provider evaluation and independent viewer/accessibility acceptance BLOCKED. |
| Backend core and Go Runner | Backend CI `verify` on Python 3.11/3.12/3.13 passed; Go Runner `make verify` passed locally (Go race, vet and six adapter tests). | Go Runner independent GR-F01/R01/R02 acceptance pending. |
| Performance | M2 mixed 1K/50 median request p95 237.021→12.587 ms after set-based persistence, three comparable trials. Original scoped-lock regression was reverted. Integrated three-trial 1K/40 mixed median p95 13.051 ms. | Clean integrated 100K/40 FAIL: 72 unsent and eight uncertain timeouts; all acknowledged spans verified. |
| Recovery | Existing encrypted backup/verify/restore and migration tests passed in Studio CI. A task-owned PostgreSQL restart, open-transaction interruption and encrypted restored-candidate cutover passed in the bounded final drill. | First post-restart API read failed on a stale connection; full external uncertain-effect recovery remains BLOCKED. |
| Independent acceptance | AF-A01–A06 and AF-H01–H06 suites are retained; no independent acceptance sign-off is claimed. | BLOCKED pending independent kit and reviewer. |

The earlier 100K/100 telemetry trial **failed**: 1,137 offers were unsent, seven requests timed out with 28 spans later visible, 448,981 acknowledged spans were verified, request p99.9 was about 595 ms and scheduling p99.9 about nine seconds. It is overload evidence, not sustainable 100/s or authoritative workflow capacity. The evidence archive is `docs/performance/evidence/m2-physical-2026-12-03.tar.gz`; SHA-256 is `a5fc28f974952734e6a680ce1099d694c0ce5d9818bb4f55ed58eb468aeed604`.

## Release verdicts

| Scope | Verdict | Reason |
| --- | --- | --- |
| Local synthetic demonstration | **PASS** | Authenticated browser and bounded recovery drill pass with a disposable provider; no public traffic or production provider. |
| Restricted customer pilot | **BLOCKED** | Clean integrated 100K failed; viewer/accessibility, genuine provider and original independent acceptance remain open. |
| Unrestricted production | **FAIL qualification** | The clean 100K gate failed; no demonstrated sustainable capacity, independent acceptance or production recovery evidence. |

No automatic merge, public deployment, purchase or production certification follows from this document.
