# Connector SDK and capability architecture (v1)

A connector is a **manifest** (`agentfabric.connector/v1`) plus reusable primitives. Nothing is hand-written per product:
catalog rows are imported or derived from existing ecosystems (OpenAPI documents, MCP `tools/list`, catalog JSON) and run
through one validator. SDK code: `agentfabric/connectors/` (standard library only). Studio integration:
`agentfabric/studio/connectors.py`, routes under `/v1/connectors`.

## Five counts, never one
| Count | Meaning | Moves when |
|---|---|---|
| discoverable | manifests imported | `POST /v1/connectors/catalog/import` |
| schema_valid | pass the versioned contract | same call (invalid entries are kept with their problems) |
| authenticated | the endpoint accepted the credential | an authenticated read (`pull`, `verify`) succeeds, or a health check the manifest marks `requires_auth` |
| executed | a real exchange with the endpoint completed | health check, pull, or a verified webhook delivery |
| verified | read-only verification bound to a provider-verified account | `POST /v1/connectors/{id}/verify` passes |

`GET /v1/connectors/counts` returns all of them (plus `connected`). A catalog entry is not a working connector. A public
health endpoint proves reachability, not authentication, so it does not move `authenticated`.

## Capability levels are claims, grants need evidence
L1 Observe, L2 Correlate, L3 Verify, L4 Reproduce, L5 Govern. The manifest *declares* levels; levels cannot be skipped
(`level_gap`). Instances start with L1 only. `POST /v1/connectors/{id}/grant`:
- L2 needs at least one completed exchange.
- L3 needs a passed verification probe, and the manifest must declare a **read-only** contract (GET/HEAD objects) bound to
  an account endpoint (`account_path`, `account_field`, optional `environment_field`).
- L4 and L5 are refused in this build (`blocked`): no trusted harness or policy engine is bound to connectors yet.
Observation never confers a higher level.

## Pluggable read-only verification
`ReadOnlyHttpProvider` (agentfabric/connectors/verify.py) implements the existing provider contract (`identity`, `status`,
`get`, `list`). Its client is built with GET/HEAD only. Authority comes from the provider itself: it reports whose credential
this is; operator-declared `expected_account`/`expected_environment` are claims compared against it (`mismatch` blocks).
A connector granted L3 appears as a provider for **its workspace only**, never overriding a built-in name, and is used by
contract evaluation, release checks and `/v1/intelligence/.../assurance`.

## Runtime primitives (`kit.py`)
Guarded egress (default: public HTTPS only; private, loopback, link-local, metadata and reserved addresses refused on every
resolved address; no redirects; `AGENTFABRIC_CONNECTOR_ALLOW_PRIVATE=1` is a deployment switch for development only), bearer /
api_key / basic headers, token-bucket rate limiter, retry with `Retry-After`, bounded pagination (cursor, offset, page),
health diagnosis (`policy`, `network`, `auth`, `protocol`), credential lifecycle (`rotation_days`: ok / rotate_soon /
expired, expiry fails the health check), HMAC webhook signatures. Credentials are encrypted with the workspace vault, are
write-only, need the `secrets` permission, and are never returned or logged.

## Mechanisms
`otlp`, `openinference`, `openapi`, `mcp`, `http`, `webhook`, `event_stream`, `sdk`, `batch_import`, `custom_adapter` are valid
manifest mechanisms. **Implemented end to end:** native OTLP (M1, `/v1/otlp/v1/traces`), `http` / `openapi` pull with health,
pagination, retry and auth, read-only verification, and signed inbound webhooks (`POST /v1/connectors/{id}/webhook`, HMAC-SHA256
of the exact body, mapped by `webhook.mapping` through ordinary ingest). **Declared but not implemented:** `event_stream`,
`batch_import`, `custom_adapter` runtimes, OAuth client-credentials token exchange (scheme accepted in manifests, no token
fetch), mTLS, MCP/A2A live discovery (manifest derivation from a `tools/list` result only), log and metric ingestion.

## Importers
`from_openapi` derives a manifest declaring L1 only (read operations observable; write operations recorded as not covered),
`from_mcp_tools` likewise. `validate_catalog` reports per-entry problems and duplicate ids. Scale check: 1,500 generated
(synthetic, schema-only) entries validate in well under a second in `studio_tests/test_connectors.py`; that proves schema
handling, not 1,500 integrations.

## Representative integrations exercised (real local services, no mocked transport)
Authenticated custom HTTP business API (bearer, cursor pagination, 429 retry, account identity, object read-back), n8n-style
signed webhook, OpenAPI- and MCP-derived manifests. OpenAI-compatible, Anthropic, LangGraph, RAG, ML batch and enterprise
application *telemetry* are covered by the native OTLP path and the Codex capture examples; their connector manifests and
live-service tests are **not** written yet.
