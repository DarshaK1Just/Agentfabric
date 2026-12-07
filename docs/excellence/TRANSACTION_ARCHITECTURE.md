# Observation and authority transaction architecture

This is one measured correction alternative on `codex/agentfabric-storage-correction`, based on the clean `d901974` diagnostic checkpoint. The accepted release is unchanged. It keeps PostgreSQL synchronous durability and the original global control-plane lock.

## Ownership map

| State or operation | Existing ownership | Correction boundary |
| --- | --- | --- |
| Native OTLP spans, provenance, conflicts and per-trace watermark | One atomic export under global `BEGIN IMMEDIATE` | One atomic export under a shared global barrier; sorted per-trace advisory locks protect first-write-wins and gap-free sequence allocation. PostgreSQL trace-row updates still serialize same-trace commits. SQLite retains `BEGIN IMMEDIATE`. |
| Native incident fingerprint, occurrence count and 50-span evidence cap | Global writer lock | Sorted fingerprint advisory locks before writes protect cross-trace incident invariants. |
| Connection receiving status and last event time | Same `connections` row updated on every export | A durable append-only receipt is committed with every nonempty valid export, including duplicate/conflict-only deliveries. Connection views derive the latest event time. The status row is updated only when transitioning to `receiving`. Legacy event ingestion keeps its existing row update. |
| Connector evidence, verification bindings, release state, ordinary configuration writes | Global `BEGIN IMMEDIATE` | Exclusive global advisory lock remains; it conflicts with the observation barrier. |
| Migration and restore | Global `BEGIN IMMEDIATE` | Exclusive global advisory lock remains; no observation transaction can overlap. Existing migration versions are append-only; migration 24 adds only the receipt table. |
| Backup | Repeatable-read snapshot | Sees committed atomic exports or none. It can copy receipt rows with the same database snapshot. |
| Intelligence projection | Per-trace `intel` advisory lock and atomic checkpoint/counter update | Reads committed trace watermarks; does not write observation rows. Existing projection lock and reread remain. |
| Authoritative jobs, leases, execution and provider reconciliation | Existing global, workspace-key or row-fenced transactions | Unchanged. These do not acquire observation ownership or a second execution state machine. |
| Retention | No qualified native telemetry retention writer identified | No new retention behavior is introduced. A future retention writer must coordinate with the observation barrier and trace/incident ownership before deletion. |

## Lock order and failure behavior

PostgreSQL native exports acquire the shared side of the **same** global advisory key used exclusively by existing default writers, then sorted trace keys, then sorted incident-fingerprint keys, before any observation write. This order avoids transaction cycles between multi-trace exports. A global writer waits for active observations and observations wait for the global writer; it cannot silently bypass migration, restore, connector or release transactions. PostgreSQL commits the receipt, spans, provenance, incidents and status transition atomically before the OTLP response. Rollback removes all of them. Connection views query the latest durable receipt and retain legacy `last_event_at` as a lower bound. The receipt contains no payload or credential.

An observation may still take an uncertain timeout if its durable commit stalls. The API must not retry such a consequential export automatically; duplicate and conflict accounting remains first-write-wins on explicit redelivery. The shared barrier can delay control-plane writes during continuous ingestion, so mixed authority/observation latency is a required gate. The append-only receipt adds one SQL insert and one index entry per nonempty export; WAL and storage cost must be measured.

The rejected alternative was another per-trace key substitution that retained the hot connection row and unprotected incident fingerprint writes. A separate queue or storage engine is not justified before this PostgreSQL correction is measured. Group commit and batching are deferred because the current API promises a durable acknowledgement for each request; an asynchronous acknowledgement would change that contract.
