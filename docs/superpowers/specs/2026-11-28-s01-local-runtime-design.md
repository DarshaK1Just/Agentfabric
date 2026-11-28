# S01 local durable runtime design

## Intent and evidence boundary

Implement the first executable public backend for AgentFabric against the contracts
in `docs/public/architecture.md`. Base revision: `0bc708199657ab91d065edc7ff058562e8e66ea3`.
That revision contains eight documentation/image files and no runtime or tests.
The separately described local prototype is unavailable here; this is original
implementation, not a claimed repair or publication of that unseen code.

S01 must be useful without paid APIs: submit a versioned workflow, run trusted
versioned Python adapters, persist facts atomically, survive process death, replay
without dispatch, and explicitly reconcile uncertain external operations.

## Approach and limits

The implementation choice is a Python 3.11+ standard-library reference runtime,
SQLite rollback journal (`DELETE`, `synchronous=EXTRA`), one live runtime owner per
database, and sequential steps in declaration order. This matches the published
local-first roadmap. A PostgreSQL scheduler now would obscure local correctness;
delegating all execution to an existing workflow engine would not implement the
research kernel. Those remain future alternatives, not agreed changes of scope.

Target Linux/POSIX local disk. Hold an advisory OS lock on the database inode for
the complete Runtime lifetime, including provider calls. Reject competing owners
and reentrant calls; reject inherited use after fork. No lease or distributed
fencing claim. Network filesystems, arbitrary untrusted Python, malicious database
administrators, hard-link/rename manipulation, and power-loss guarantees on lying
storage hardware are outside this reference trust model.

No HTTP server, frontend, LLM key, adaptive policy, multi-tenant security boundary,
automatic effect retry, or 1,000-in-flight achievement in S01. A namespace scopes
identity; it does not authenticate or isolate tenants.

## Public interface

```python
with Runtime(path, registry=None) as runtime:
    state = runtime.submit(namespace, run_id, definition, inputs)
    state = runtime.run(namespace, run_id, max_steps=None)
    state = runtime.replay(namespace, run_id, use_checkpoint=True)
    checkpoint = runtime.checkpoint(namespace, run_id, at_seq=None)
    state = runtime.cancel(namespace, run_id)
    state = runtime.resolve_effect(namespace, run_id, step_id, effect_key,
        attempt=1, outcome="succeeded", result={...}, evidence={"source": "ledger", "reference": "..."})
    history = runtime.events(namespace, run_id)

registry.register(name, version, kind, handler)
# handler(context: ToolContext) -> JSON value
# context: namespace, run_id, step_id, inputs, args, outputs, effect_key
```

`definition` is a strict object with `schema_version: 1`, `name`, `version`, and
`steps`. Each step has exactly `id`, `tool`, `version`, `kind` (`pure` or `effect`),
and optional `args` (defaults to `{}`). Steps have unique IDs and execute in list
order. At most 256 steps. No arbitrary expression evaluator or dynamic code load.
Inputs, args, and results are bounded JSON: string-key objects, arrays, strings,
finite numbers, booleans, and null; at most 1 MiB per serialized value and depth 64.
The complete normalized definition is also limited to 1 MiB. Internal aggregate
state/journal envelopes can contain multiple bounded values. Python's configured
integer conversion limit applies; arbitrarily wide integers are not supported.
Identifiers are ASCII letters/digits/underscore/hyphen/dot, 1–128 characters.
Canonical JSON sorts keys and preserves numeric representation (1 differs from
1.0); reject nonfinite numbers, nonstring keys, and unsupported Python values.
Strings and keys contain Unicode scalar values; reject surrogate code points to
prevent lossy JSON roundtrips and key aliasing.

Every dispatch loads the committed definition. Identical canonical definition and
inputs for the same `(namespace, run_id)` return the existing run; conflicts raise
`IdentityConflict` before a tool is called. The registry rejects duplicate binding
and checks exact tool name/version/kind before dispatch. Adapter authors must bump
versions when behavior changes. Pure means rerunnable without external effects;
this is a trusted adapter contract, not enforced sandboxing. Context values are
copies; adapter mutation cannot change committed identity or prior outcomes.

## State and events

The journal is authoritative; a transaction appends an event, advances the scalar
per-run sequence/head hash, and writes the reduced state projection together.
Use compare-and-swap on the prior sequence. Event hashes bind namespace, run ID,
sequence, type, payload and previous hash. Hashes detect inconsistent history;
they do not authenticate against an attacker who can rewrite the whole database.

State contains `namespace`, `run_id`, `definition`, `inputs`, `definition_hash`,
`input_hash`, `status`, `cancel_requested`, `seq`, and per-step `steps` records.
Each step record has `status`, `attempt`, `effect_key`, `result`, and `error`.
Statuses: run `pending/running/uncertain/succeeded/failed/cancelled`; step
`pending/running/uncertain/succeeded/failed`. Terminal runs do not reopen.

Events: `RunAdmitted`, `PureStarted`, `EffectIntent`, `PureRecovered`,
`StepSucceeded`, `StepFailed`, `EffectUncertain`, `EffectResolved`,
`CancelRequested`. A deterministic reducer validates predecessor state and event
payload. Projection, identity, event sequence and hash chain are checked on load.

PureStarted commits before a pure handler. On restart its running step returns to
pending via PureRecovered. EffectIntent atomically marks an effect step running
and commits the stable key before dispatch. There is no separate half-claimed
effect state: crash before intent leaves eligible pending work. A pending intent
after restart becomes uncertain, even if dispatch may not have happened. A handler
exception or unserializable result is uncertain for effectful tools, failed for
pure tools. Persist error category, not arbitrary exception text containing secrets.

Stable effect key = SHA-256 of canonical structured identity including namespace,
run ID, committed definition hash and step ID; it never includes attempt number.
Provider calls run outside SQLite transactions while the runtime ownership lock
remains held. There is no blanket exactly-once claim.

## Reconciliation and cancellation

Resolution requires the exact pending key, pending attempt number, and nonempty
evidence `source` and `reference`, from a trusted local operator/provider adapter.
Allowed outcomes:
`succeeded` (record result), `failed` (record confirmed failure), `not_applied`
(permit a new attempt with the same key). Preserve evidence in history. Invalid or
duplicate resolution is rejected. The runtime cannot verify a human's claim about
an arbitrary external service; S03 must add authenticated governed APIs.
Failed and `not_applied` resolutions require `result=None`. A confirmed failed
effect terminates the run as failed even after a cancellation request; its
`cancel_requested` flag and evidence remain visible. Operational calls through an
inherited post-fork Runtime are rejected. Python fork hooks automatically detach
inherited owner descriptors without unlocking the parent's ownership or touching
inherited SQLite; a process-global guard synchronizes open/register/close with
fork. Child `close()` is harmless. Reconciliation snapshots caller result/evidence
at entry, and storage snapshots each event before reduction/hash/serialization.

Cancellation is synchronous between dispatches. Calls on a busy runtime are
rejected; there is no asynchronous interrupt of arbitrary Python. A recovered
outstanding effect must remain uncertain with `cancel_requested=True` until
resolved. Confirmed success or nonapplication after cancellation cannot dispatch
later steps. A cancellation request is not evidence that a remote effect stopped.

## Checkpoints

Store snapshot at an actual historical sequence with its event-prefix hash and
snapshot digest. On checkpoint replay, validate the prefix event chain and reduce
the prefix to compare the actual snapshot, then reduce the suffix. Compare final
state with the durable projection. Corruption fails closed with `IntegrityError`.
This baseline deliberately validates O(history) work: it demonstrates correctness,
not a checkpoint speedup. No tool registry or provider is consulted during replay.

## Acceptance and delivery

Use unittest with real SQLite files. Include strict malformed-input cases, duplicate
and conflicting admissions, committed-definition authority, mutable input/context,
terminal-state checks, cancellation, failed transactions, missing/tampered history,
forged historical checkpoints, and generated deterministic replay equivalence.
Subprocess tests must send SIGKILL at persistence/dispatch boundaries and compare
an independent SQLite fake-provider ledger with runtime state. Also reject a second
live owner, allow ownership after death, and reject post-fork inherited runtimes.

Deliver source, CLI inspection/replay, deterministic example and real crash demo,
CI, commands that work from a clean checkout, raw benchmark samples and environment
metadata, and an audit with explicit unresolved scope. Independent review runs
against a committed revision in a separate checkout. Keep all S02–S08 claims as
targets. Do not claim full backend completion merely because S01 tests pass.
