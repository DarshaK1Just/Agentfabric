# Release candidate capability matrix

Revision scope: backend integration branch `codex/product-convergence-rc`, Studio `codex/m5-integrated-studio`, frozen Go Runner `ead77ac9f9a190a812c860cd714f5dbe8d41bc5e` (contains `0d26eed8`). This matrix describes implemented interfaces, not production certification.

| Journey | Implemented and verified locally | Limits |
| --- | --- | --- |
| Connect | Authenticated runtime/SDK keys and native connector catalog, configuration, health, pull, verification and authority state. Studio renders granted levels and authority problems from the backend. | Built-in bounded mechanisms only. No OAuth, mTLS, MCP/A2A, custom adapter upload, streams or general batch import. L4/L5 authority is blocked. A health check is reachability, not an executed exchange. |
| Observe | Native OTLP spans with immutable provenance, trace relationships, incidents, watermark pagination and integrity readback; connector observations have durable provenance. | No native logs or metrics ingestion. Observations never establish business success. |
| Investigate and diagnose | Rule-based hypotheses, missing telemetry, linked incidents, contradictions and uncertainty; Studio identifies cause as not established. | Strength is not a calibrated probability. Telemetry-invisible failures require other evidence. |
| Find gaps and verify | Trace-specific gaps and abstention; connector binding; read-only plan, explicit operator approval, idempotent execution, immutable verification evidence, independent outcome. | A connector must have current verification authority. Approval expires; no business write is made. |
| Assess change and improvement | Explicit projection, graph, observational change impact and recommendations. Studio separates predicted, observed and experimental impact. | No causal claim without an experiment. Recommendations are not applied automatically. |
| Authoritative execution | Existing admission, journal, replay, mediated effect intent, lease fencing and uncertain-effect resolution. Go Runner remains frozen. | Telemetry throughput does not establish authoritative workflow throughput. Original 1,000 overlapping workflows and cost-per-verified-success gates remain unqualified. |
| Performance | PostgreSQL set-based all-new single-trace persistence, retained M2 harness, three clean integrated 1K ingestion/query/mixed trials, 100K retained-history query and active visibility probes. | Integrated 100K/40 failed with 72 unsent offers and eight uncertain timeouts; no sustained 100K or authoritative workflow capacity claim. Global advisory lock and fallback per-span SQL remain. |

Studio currently presents a live view only after authenticated proxy access. Its static integration cards are explicitly setup guidance. Connector catalog entries never appear as connected unless the backend reports a connection. The local provider demonstration is a disposable test double, not an external production connector.

## Connector mechanism matrix

| Mechanism | Runtime state | Evidence boundary |
| --- | --- | --- |
| Native OTLP traces | Implemented and tested with genuine SDK capture | Telemetry observation; no business authority. |
| HTTP and OpenAPI pull | Implemented and tested against local authenticated services | Bounded pagination, rate limit, retry and egress guard; records persist with source provenance. |
| HTTP read-only verification | Implemented and tested against a local provider double | Requires current L3 authority and provider-reported account binding; approval creates separate immutable evidence. |
| Signed webhook | Implemented and tested with local HMAC delivery | Exact-body signature and durable observations; no arbitrary sender trust. |
| OpenAPI/MCP manifest derivation | Schema derivation only for MCP; OpenAPI can feed the HTTP runtime | A derived catalog item is not connected or verified. |
| OAuth, mTLS, streams, batch import, custom adapters, live MCP/A2A | Unsupported runtime | Manifest values alone confer no working integration. |
| OpenAI-compatible, Anthropic, LangGraph, RAG/vector, ML batch and enterprise apps | No product-specific verified connector | Existing telemetry SDK captures do not imply a live connector. |

The authoritative per-instance count is from `GET /v1/connectors/counts`, and current grants and problems come from each connector's `authority` and `granted_levels`. L2 needs a completed data exchange; L3 needs current provider verification; L4/L5 are blocked. See `docs/connector-sdk.md` for the manifest contract and exact tested local doubles.
