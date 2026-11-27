# ADR 0002: Journal facts and checkpoints atomically; replay without providers

## Status

Accepted — 2026-11-27.

## Context

S01 must demonstrate restart/replay without coupling the runtime to SQLite or a
model provider. A provider call can have an uncertain external effect, and a
crash between intent and completion cannot be treated as a safe retry.

## Decision

Use a typed immutable event record with sequence-derived logical time. Runtime
commands depend on journal/provider ports. The SQLite adapter appends each event
and replaces the corresponding materialized checkpoint in one immediate
transaction. Replay is a pure reducer over journal events. External tasks write
`effect_intended` before calling the provider; recovery of an intent lacking
`effect_completed` records task uncertainty and moves the workflow to
`needs_reconciliation`.

## Consequences

The S01 runtime can be replayed and tested offline, and another persistence
adapter can implement the journal port. It does not solve distributed ownership,
fencing, or exactly-once effects; those are explicit S02 design requirements.
