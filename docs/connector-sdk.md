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
- L2 needs at least one completed **data exchange** (a pull or a signed webhook delivery). A passing health check is not one.
- L3 needs a *current* passed verification probe, and the manifest must declare a **read-only** contract (GET/HEAD objects) bound to
  an account endpoint (`account_path`, `account_field`, optional `environment_field`).
- L4 and L5 are refused (`blocked`): no trusted harness or policy engine is bound to connectors. They stay disabled until real
  execution and governance contracts exist.
Observation never confers a higher level.

## Authority lifecycle (what a grant is bound to)
An instance has a **fingerprint** over (manifest digest, endpoint, credential revision, expected account, expected environment).
Verification records the fingerprint and the account and environment the provider reported (`bound_account`, `bound_environment`).
- `PATCH /v1/connectors/{id}` changes endpoint, credential or expectations. Any real change **invalidates**: grants return to L1,
  verification, authentication and exchange counters are cleared, `config_revision` increments, and the event is kept in
  `GET /v1/connectors/{id}/invalidations` (previous grants included). An unchanged patch does nothing.
- Re-importing a **different** manifest for an entry invalidates every instance of that entry (`manifest_changed`); an identical
  re-import changes nothing.
- A connector contributes a verifier only while all hold: L3 granted, fingerprint equals the verified one, manifest unchanged,
  credential not expired, and the provider still reports the verified account and environment (checked live; a different account
  makes the provider `blocked` with `account_differs_from_expectation`).
- An **expired** credential (`rotation_days`) is never sent: health check fails with `credential_expired`, pull and verify answer
  409, and the connector stops acting as a verifier.
`GET /v1/connectors/{id}` reports `authority: {valid_as_verifier, problems[]}`.

## Egress, limits
Egress is enforced at the connection: the address is resolved and judged again when the socket opens and only a judged address is
connected to, so a name that changes after the preflight check (DNS rebinding) is refused; redirects are refused. Responses are
capped at 4 MB and larger ones are an error (`response_too_large`), never truncated. Manifests bound `rate_per_s` (<=1000), `burst`
(<=1000) and `page_size` (<=1000); pulls are bounded by pages, items and a time budget.

## Durable evidence from a pull
`observe.record.key` (`$.path`) names the field that identifies a record. Each pull is an **exchange** (`GET .../exchanges`:
status, config revision, fingerprint, manifest digest, counts). Page by page, records, counters and a resume checkpoint commit
together: an interrupted pull keeps what it read and the next pull resumes from the saved query. Records are redacted, bounded
(64 KB), hashed over key and content, and stored once per distinct content; an unchanged record is a duplicate, a changed one a new
version (history kept); records without a usable key are rejected and counted by reason. `GET .../observations?after&limit` pages
them and recomputes every hash (`integrity_verified`). They are `connector_observation` evidence, `business_outcome: unverified`.
A health check proves reachability only; `executed` counts completed data exchanges.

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

## Mechanisms: implemented vs not
`otlp`, `openinference`, `openapi`, `mcp`, `http`, `webhook`, `event_stream`, `sdk`, `batch_import`, `custom_adapter` are *valid manifest
values*. A valid manifest value is **not** a working runtime.

**Implemented and tested** (real local services, no mocked transport): native OTLP traces (`/v1/otlp/v1/traces`); `http` and `openapi`
pull with health check, bearer/api-key/basic auth, cursor/offset/page pagination, retry with `Retry-After`, local rate limit and
egress guard; read-only verification bound to a provider-reported account; signed inbound `webhook` events (HMAC-SHA256 over the exact
body, mapped by `webhook.mapping` through ordinary ingest).

**Unsupported in this build (do not rely on, none is tested):**
| Capability | State |
|---|---|
| OAuth 2 client-credentials | scheme accepted in a manifest; **no token exchange, refresh or storage of tokens** |
| mTLS | scheme accepted in a manifest; **no client certificate handling** |
| `event_stream` (SSE, Kafka, queues) | manifest value only; no consumer |
| `batch_import` | manifest value only; no file/object import runtime |
| `custom_adapter` (Python/TypeScript plug-ins) | manifest value only; no loader or sandbox |
| MCP and agent-to-agent live discovery or transport | a manifest can be *derived* from a supplied `tools/list` result; AgentFabric never connects to an MCP server or A2A peer |
| `openinference` semantic mapping | manifest value only; spans are stored as native OTLP attributes |
| Logs and metrics ingestion | not implemented |
| **L4 Reproduce, L5 Govern grants** | **unbound**: `grant` refuses with `blocked`; no trusted harness or policy engine is attached to connectors |
| Credential rotation automation | only the lifecycle *state* (ok / rotate_soon / expired) and an expiry-failing health check |

Not advertised because untested: OpenAI-compatible, Anthropic, LangGraph, RAG/vector, ML batch and enterprise application
*connectors*. Their traffic can arrive as native OTLP, and the Codex capture examples exist, but there is no manifest or
live-service connector test for any of them in this branch.

## Importers
`from_openapi` derives a manifest declaring L1 only (read operations observable; write operations recorded as not covered),
`from_mcp_tools` likewise. `validate_catalog` reports per-entry problems and duplicate ids. Scale check: 1,500 generated
(synthetic, schema-only) entries validate in well under a second in `studio_tests/test_connectors.py`; that proves schema
handling, not 1,500 integrations.

## Integrations actually exercised by tests
An authenticated custom HTTP business API (bearer auth, cursor pagination, a 429 retried once, account identity, object read-back), an
n8n-style signed webhook, and OpenAPI- and MCP-derived manifests (schema derivation only). Nothing else is claimed.
