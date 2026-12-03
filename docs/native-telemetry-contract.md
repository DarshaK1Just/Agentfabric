# Native telemetry observation contract v1

This research branch changes `POST /v1/otlp/v1/traces` to store **native trace observations**. It does not create an authoritative execution, registered agent revision, provider effect, or release decision. `POST /v1/ingest/events` and its AF-A06 immutable agent/revision guard retain their previous meaning and commitment versions. Existing OTLP-to-external-execution behavior is available only through the deprecated, explicit `POST /v1/otlp/legacy/v1/traces` route for migration testing. That legacy route remains limited to its old single-agent identity model; do not send native distributed traces to it.

## Identities and trust

The authenticated API key supplies the workspace. Its registered connection supplies the source. Native `trace_id` and `span_id` identify an observation within that workspace. A trace may contain multiple `service.name` values, `service.version` values, instrumentation scopes and roots. These remain per-span attributes; none becomes a registered agent or authoritative execution identity. `agentfabric.revision` is retained only as an observed resource attribute. A span can have multiple authorized source connections. Externally supplied trace attributes cannot grant workspace or provider authority. The current backend has no first-class project namespace; project scoping is therefore **unsupported**, rather than inferred from untrusted attributes.

`GET /v1/telemetry/traces/{trace_id}` returns `trust_class=telemetry_observation`, `business_outcome=unverified`, and `completion=unknown`. It pages at most 1,000 spans with `offset` and `limit`; a page reports `page_integrity_verified`, while `integrity_verified` requires the whole trace to fit in that response. `GET /v1/telemetry/traces/{trace_id}/verify` checks all stored pages up to 100,000 spans and reports a bounded incomplete result above that limit. `structure=connected` means a root was seen and all returned parent IDs exist in the returned page. It does not certify that all spans were exported. `structure=partial` covers missing roots, missing parents or truncated readback. Sampling and missing telemetry therefore cannot create a success verdict. Reader access is workspace-scoped; a foreign trace returns 404.

## Storage and normalization

Migration 17 adds telemetry-only trace, span and source tables. The normalized record has schema `otlp-trace-observation/v1`; it preserves service/resource attributes, service version, scope name/version/attributes/schema URL, span name/kind/status/flags, parent and link IDs, span events, and start/end timestamps as decimal nanosecond strings. Secret-looking values and GenAI content are redacted under the existing policy. Attribute count, string length, event/link count, record size, decompressed body and spans per export are bounded. Some native fields, including raw bytes, dropped-attribute counts, trace state and nonselected event/link metadata, are not retained. `raw_sha256` identifies the received wire envelope without storing sensitive raw content. The read API recomputes per-span and per-source hashes and checks stored counts; these are local integrity checks, not an external notarization or historical commitment upgrade.

The entire bounded export commits in one transaction. Exact span retries count as duplicates. A previously stored span ID with different normalized metadata returns HTTP 409 and rolls back the export. Invalid individual spans receive an OTLP partial-success response with `rejectedSpans` and accepted/rejected count headers; malformed requests, oversized requests and immutable conflicts reject the whole export. A supplied service name/version beyond the supported 128-character identity bound is rejected instead of silently truncated. The response headers are `X-AgentFabric-Accepted-Spans`, `X-AgentFabric-Duplicate-Spans`, `X-AgentFabric-Rejected-Spans`, and `X-AgentFabric-Observation-Schema`. HTTP 200 means the accepted observations committed locally; it does not imply independent provider verification or crash-recovery qualification. Native decode and storage errors use OTLP Status encoding; authentication and middleware size errors still use the Studio JSON error envelope.

The new path supports OTLP/HTTP JSON and protobuf with gzip/deflate request compression. OTLP/gRPC, logs, metrics and generic vendor adapters are unsupported here. This behavior follows the [OpenTelemetry OTLP/HTTP response rules](https://opentelemetry.io/docs/specs/otlp/) and [versioned trace schema](https://github.com/open-telemetry/opentelemetry-proto/blob/main/opentelemetry/proto/trace/v1/trace.proto) for the selected fields; the internal normalization schema remains explicitly separate.

## Migration and rollback

The migration is additive and leaves historical external executions and commitments untouched. A pre-migration backend cannot open a database after migration 17; rollback requires a quiesced restore of the pre-migration database snapshot and the frozen release, not an in-place schema downgrade. Do not reinterpret legacy OTLP `execution_finished` rows as independently verified business success. No existing provider grants, policy revisions or customer credentials are changed by this branch.

## M1 corrections (claude/m1-native-correctness)

**Acknowledgement and conflicts.** An export is acknowledged per span. A span whose identity (workspace + trace + span)
already exists with a different normalized record is *never* overwritten; the offer is recorded durably in
`telemetry_span_conflicts` (offering connection, stored and offered hashes, raw export SHA-256) and counted as rejected.
The rest of the export is committed and the response is OTLP partial success (HTTP 200, `partialSuccess.rejectedSpans`,
`X-AgentFabric-Conflicting-Spans`). A 4xx would make a standard exporter drop unrelated valid spans. Invalid spans are
counted the same way. Trace reads expose `conflicting_offers`.

**Pagination.** `GET /v1/telemetry/traces/{id}?cursor=<span_id>&limit=N` pages by span id (immutable keyset order);
`offset` is removed. A walk never repeats or shifts a span while ingestion continues. A span that arrives behind the
cursor after the walk passed it is not returned by that walk; compare `total_span_count` and `as_of` across pages to
detect it. `next_cursor` is null on the last page; `complete_readback` is true only for a single-page full read.

**Routes (compatibility change, deliberate).** `/v1/otlp/v1/traces` stores native observations only. Single-agent
projection into legacy execution events and incidents (service name = agent) moved to
`/v1/otlp/legacy/v1/traces`. Exporters that pointed at the standard route and relied on incidents must switch routes.

**Migration 17** is additive (4 new tables). An older binary refuses a version-17 database; rollback is restore from a
pre-upgrade backup. Covered by `studio_tests/test_native_migration.py` (16 to 17 upgrade, re-run, old-binary refusal,
encrypted backup and restore with provenance and conflicts).
