# AgentFabric excellence qualification scorecard

**Reference candidate:** backend `966d5982eee3f54533d857e4d5edd5a2f9e9579f`, Studio `fbbdce4223f23cfa2ec2f8f68b340bfab1215824`, Go assembly `ead77ac9f9a190a812c860cd714f5dbe8d41bc5e` and runner source `0d26eed8b58c5b6d949c8e00686e9576934dc3cd`. The checksummed V1 package is `AgentFabric-Integrated-RC-966d598-fbbdce4`. This excellence branch adds diagnostic instrumentation; it has not become a release candidate. Historical V1 and M2 results retain their original revisions.

PASS means the stated *bounded* requirement was verified on its cited revision. It is never a substitute for original independent acceptance. FAIL means observed evidence violates a stated target. BLOCKED identifies the missing prerequisite. No aggregate rating is assigned.

| Dimension and bounded requirement | Verdict | Exact evidence and limit |
| --- | --- | --- |
| Architecture and maintainability: one authoritative state machine and preserved transaction protections | PASS | Implementer scope: `docs/public/architecture.md`, `docs/product-convergence/REQUIREMENT_TEST_MATRIX.md`; current PR #22 CI. Independent architecture review BLOCKED. |
| Execution reliability: original AF-H01–H06 and 1,000 overlapping workflows | BLOCKED | `docs/product-convergence/INDEPENDENT_ACCEPTANCE_HANDOFF.md`; no original independent probes or 1,000-workflow campaign on this candidate. |
| Security and tenant isolation: original AF-A01–A06 | BLOCKED | `docs/product-convergence/REQUIREMENT_TEST_MATRIX.md`; implementer regression passes do not transfer independent certification. |
| Evidence integrity for acknowledged native spans | PASS | Bounded: `docs/product-convergence/FINAL_V1_QUALIFICATION.md`: 453,144 acknowledged spans readback-verified in failed 100K/40 trial. Live readback is not crash durability. |
| Ingestion and query latency in three short integrated 1K/40 trials | PASS | Short duration: `docs/product-convergence/FINAL_V1_QUALIFICATION.md`: ingestion p95 12.121–16.942 ms, query p95 9.697–13.418 ms in mixed trials. |
| Evidence visibility p95 ≤500 ms under bounded active ingest | PASS | Historical 100-offer probe: 100/100 acknowledged and visible; acknowledgement-to-readback p95 upper bound 16.925 ms. Not a crash-durability result. |
| Eligible in-process hot paths p99 <1 ms on current candidate | BLOCKED | No revision-bound, uncontaminated microbenchmark with declared eligibility and resource envelope. |
| Clean sustained 100K/40 and p99.9 ≤500 ms | FAIL | Sealed V1 run: 72 unsent, eight uncertain timeouts. Instrumented revision `b47c76b` repeated the 100K/40 failure: 358 unsent, four uncertain timeouts, request p99.9 970.262 ms, arrival p99.9 12,029.262 ms; all 452,579 acknowledged spans verified. `SUSTAINED_100K40_2026-12-05.md` shows synchronized WAL/data-file I/O waits and advisory-lock convoy. |
| Burst recovery, tenant skew and sustained fairness | BLOCKED | Two-tenant 1K sample is bounded; no burst-recovery or skew boundary under retention. |
| Horizontal scalability and 100M workflows/day planning load | BLOCKED | No multi-replica efficiency or authoritative workflow-throughput campaign; span ingestion cannot establish workflow capacity. |
| Storage and infrastructure efficiency | BLOCKED | Historical 100K/40 measured ~2,136 database bytes and ~3,987 WAL bytes per acknowledged span, but no equivalent-quality cost or target resource budget. |
| Connector interoperability on currently supported native OTLP, bounded HTTP/OpenAPI pull and HMAC webhook | PASS | Local supported scope: `docs/product-convergence/CAPABILITIES.md`, `docs/connector-sdk.md` and unified local demonstration. |
| Universal integration, native logs/metrics, OAuth, live MCP/A2A and 1,000+ integrations | BLOCKED | Current capability matrix marks these unsupported; no discoverable/authenticated/executed/verified 1,000-integration result. |
| Intelligence diagnosis accuracy and calibrated uncertainty | FAIL | `docs/product-convergence/FINAL_V1_QUALIFICATION.md`: top-1 root service equals first-error baseline; category accuracy 63.59–65.00%, zero abstentions and several invisible strata at 0%. External evaluation BLOCKED. |
| Independent outcome assurance on local read-only provider double | PASS | Synthetic only: existing approved/bound verification demo and browser journey; real provider and original AF-A/H probes BLOCKED. |
| Developer experience and customer UI journey | PASS | Guided local scope: authenticated desktop/mobile browser evidence and final Studio CI. Unassisted onboarding timing, viewer denial, broad accessibility and outage variants BLOCKED. |
| First useful telemetry ≤5 minutes and investigation ≤10 minutes | BLOCKED | No unassisted external developer timing; `CUSTOMER_VALIDATION.md` defines the measurement protocol. |
| Operational recovery of read-only API after database readiness | PASS | Bounded: `docs/excellence/RECOVERY_HTTP_RECHECK.md`: exact corrective candidate, three task-owned PostgreSQL restarts, first trace and integrity GET 200 with matching payload hash. In-flight writes, external effects and contractual RTO/RPO remain BLOCKED. |
| Competitive differentiation and 25% lower cost per verified successful task | BLOCKED | `docs/performance/COMPETITIVE_BENCHMARK.md` lacks equivalent-quality completed comparison; synthetic RCA is tied with a competent baseline. |
| Customer adoption, pricing and economics | BLOCKED | No external conversations, unassisted integrations, paid commitment or willingness-to-pay evidence. Founder package is a protocol, not customer results. |

## Release decision at the reference candidate

| Scope | Verdict | Restriction |
| --- | --- | --- |
| Guided local synthetic demonstration | PASS | Disposable, private, supported examples only. |
| Restricted external customer pilot | BLOCKED | Needs clean sustained envelope, original independent acceptance, external provider/security validation and explicit operational owner. |
| Unrestricted production | FAIL qualification | Sustained capacity, recovery, external interoperability and independent certification are absent. |
| Hyperscale deployment | FAIL qualification | 100M workflows/day and fivefold peak are planning requirements, not measured capacity. |

The diagnostic result is one failed trial on the clean instrumented branch. A positive sustained-capacity claim still requires at least three comparable complete runs meeting the original gate. The original V1 failure and this negative result remain preserved.
