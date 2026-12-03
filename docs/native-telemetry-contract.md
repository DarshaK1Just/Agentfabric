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

**Schema.** Migration 17 is exactly as already applied to Codex databases. Migration 18 adds the watermark
(`ingest_seq` on traces and spans, backfilled from `received_at, span_id` for existing 17 data), bounded conflict
evidence and native incidents. Upgrading from 16 applies both. An older binary refuses a newer database; rollback is
restore from a pre-upgrade backup.

**Snapshot traversal.** Every stored span gets a per-trace ingest sequence 1..N, assigned under the trace row lock so
commits happen in sequence order and a watermark W names exactly spans 1..W with no gaps.
`GET /v1/telemetry/traces/{id}?limit=N` pins the current `watermark`; follow `next_after` with `after=<next_after>&
watermark=<W>` until `next_after` is null. The walk returns each span <= W exactly once whatever is ingested meanwhile.
`newer_available` reports spans beyond W; `continue_from` (= W) is the `after` value for the next walk, so incremental
readers omit nothing. Invalid or future watermarks are 422. Tested with concurrent writers and chained walks.

**Acknowledgement and conflicts.** Acknowledgement is per span. A span that already exists with a different normalized
record is never overwritten; the rest of the export is committed and the response is OTLP partial success (HTTP 200,
`partialSuccess.rejectedSpans` counting invalid plus conflicting spans, `X-AgentFabric-Conflicting-Spans`). Evidence of
conflicts is bounded: one row per distinct (span, connection, offered record) with a delivery count, at most 16 distinct
offers per span, further distinct offers only increment `conflict_overflow`. `conflicting_offers` on a trace read is the
total number of rejected conflicting deliveries, kept or counted.

**Native incident detection.** A newly stored span with error status or an `exception` event creates or updates an
*observed* incident grouped by (service, span name, error type, normalized message). Duplicate deliveries do not
increase `occurrence_count`. `GET /v1/telemetry/incidents` and `/{id}` return service identity, the first 50 evidence
spans with their ancestry across services, `ancestry_complete`, `uncertainty`, `cause: "not_established"` and
`verification: "none"`. They never create executions, agents or legacy incidents and are classified
`observed_service_error` with `business_outcome: "unverified"`.

**Routes and the upgrade path for existing exporters.** `/v1/otlp/v1/traces` is native: it stores observations and now
detects observed incidents, so an exporter that stays on this route keeps incident detection (as telemetry incidents).
Exporters that need the previous single-agent behaviour (service name = agent, execution-bound incidents and
reproduction) switch to `/v1/otlp/legacy/v1/traces`; there is no header switching between the two. Incident lists that
were read from `/v1/incidents` for OTLP traffic should also read `/v1/telemetry/incidents`.
