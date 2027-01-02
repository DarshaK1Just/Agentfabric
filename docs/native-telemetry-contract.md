# Native telemetry observation contract v1 (consolidated for backend M1, schema 18)

This is the single description of current behavior. Earlier drafts described offset pagination and an all-or-nothing
HTTP 409 on conflicting spans; **both are obsolete** and no longer exist.

## Scope and trust
`POST /v1/otlp/v1/traces` stores **native trace observations**. It creates no authoritative execution, registered agent
revision, provider effect or release decision. `GET /v1/telemetry/traces/{id}` always reports
`trust_class=telemetry_observation`, `business_outcome=unverified`, `completion=unknown`. `POST /v1/ingest/events` and its
AF-A06 immutable agent/revision guard are unchanged. Single-agent projection into legacy execution events and incidents
(service name = agent, execution-bound incidents, reproduction) is available only on the explicit, deprecated
`POST /v1/otlp/legacy/v1/traces`; it keeps its old identity model, so do not send native distributed traces to it. There is no
header switching between the two routes. Observed incidents are detected on the native route (below), so exporters that stay
on it lose no incident detection; they now see it under `/v1/telemetry/incidents`.

## Identities
The API key supplies the workspace; its registered connection supplies the source. `trace_id` + `span_id` identify an
observation within a workspace. One trace may contain many `service.name`, `service.version`, scopes and roots; these stay
per-span attributes and never become an agent or execution identity. A span may have several authorized source connections.
Trace attributes cannot grant workspace or provider authority. Project scoping is unsupported (not inferred from attributes).

## Storage and normalization
Schema `otlp-trace-observation/v1`: service/resource attributes, service version, scope, span name/kind/status/flags, parent
and link ids, events, nanosecond timestamps as decimal strings. Secret-looking values and GenAI content are redacted, with
one exemption: a numeric LLM usage counter (`*tokens`, `token_count*`) is kept because it is a count, not a credential. Sizes
are bounded. Not retained: raw bytes, dropped-attribute counts, trace state, unselected event/link metadata. `raw_sha256`
identifies the received envelope. Reads recompute per-span and per-source hashes: local integrity checks, not notarization.
Supported: OTLP/HTTP JSON and protobuf, gzip/deflate. **Unsupported:** OTLP/gRPC, logs, metrics, vendor adapters.

## Acknowledgement and conflicts (partial success, never a 409)
Acknowledgement is per span in one transaction per export. Exact retries count as duplicates. Invalid spans and spans that
conflict with a stored span are *rejected individually*; every other span in the export is committed. The response is OTLP
partial success (HTTP 200): `partialSuccess.rejectedSpans` = invalid + conflicting, with `errorMessage`, plus headers
`X-AgentFabric-Accepted-Spans`, `-Duplicate-Spans`, `-Rejected-Spans`, `-Conflicting-Spans`, `-Observation-Schema`. A conflict
is a span id that already exists with a different normalized record. **First write wins; the stored span is never altered.**
The offer is kept as evidence in `telemetry_span_conflicts`: one row per distinct (span, connection, offered record) with a
delivery count and the first raw-export hash; at most 16 distinct offers per span, further distinct offers only increment
`conflict_overflow`. Repeated identical conflicting deliveries therefore cannot grow storage. Whole-request failures still
reject the whole export: malformed or oversized bodies, over-limit span count, authentication. HTTP 200 means the accepted
spans are committed locally; it is not provider verification or crash-recovery qualification. Native errors use OTLP Status
encoding; authentication and size middleware errors use the Studio JSON envelope.

## Reading a trace: span-membership snapshot vs mutable metadata
Each stored span gets a per-trace **ingest sequence** 1..N assigned under the trace row lock, so same-trace exports commit in
sequence order and a watermark W names exactly spans 1..W with no gaps.

Walk: `GET /v1/telemetry/traces/{id}?limit=N` pins the current `watermark` W. Follow `next_after` with
`?after=<next_after>&watermark=<W>` until `next_after` is null. **Membership is an immutable snapshot:** the walk returns each
span with sequence <= W exactly once, in sequence order, whatever is ingested meanwhile. `newer_available` says spans beyond W
exist now; `continue_from` (= W) is the `after` value for the next walk, so incremental readers omit nothing. Invalid or future
watermarks and negative `after` are 422. `complete_readback` is true only for a single-page full read.

**Not part of the snapshot** (mutable, read as of the request, and may differ between two pages or two walks at the same W):
`source_connections`, `source_exports`, `source_count` (a later duplicate delivery from another connection adds a source to an
old span), `conflicting_offers`, `as_of`, the `first_seen_at` values inside `source_exports`, and the verdicts derived from them
(`page_integrity_verified`, `integrity_verified`). Span *content* and *membership* at W never change; provenance and conflict
evidence only grow. `structure=connected` means a root was seen and every parent id in the returned page exists in that page; it
does not certify that all spans were exported. `GET .../verify` checks every page of one snapshot up to 100,000 spans and
reports a bounded incomplete result above that. Foreign traces are 404.

## Observed incidents
A newly stored span with error status or an `exception` event creates or updates an observed incident grouped by (service,
span name, error type, normalized message); duplicate deliveries do not raise `occurrence_count`. `GET /v1/telemetry/incidents`
and `/{id}` return service identity, up to 50 evidence spans with cross-service ancestry, `ancestry_complete`, `uncertainty`,
`cause: not_established`, `verification: none`. They create no executions, agents or legacy incidents and are classified
`observed_service_error`, `business_outcome: unverified`.

## Migration and rollback
Migration 17 (telemetry tables) is exactly as already applied to existing databases and is never rewritten. Migration 18 adds
the ingest watermark (backfilled deterministically from `received_at, span_id` for existing data), conflict evidence and
incidents. Upgrades from 16 and from a populated 17 are tested. A binary older than the database refuses to open it; rollback
is a quiesced restore of a pre-upgrade backup, not an in-place downgrade. Encrypted backup/restore preserves spans, sources,
conflicts and incidents. Legacy OTLP `execution_finished` rows are never reinterpreted as verified business success.
