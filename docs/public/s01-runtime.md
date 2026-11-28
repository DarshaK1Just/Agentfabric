# S01 local runtime: implementation and operating contract

This branch contains a candidate for the first executable public AgentFabric backend. It is a
local reference runtime for the S01 contracts, not the complete target platform.
It runs on Python 3.11+ and Linux/POSIX with local-disk SQLite and has no runtime
third-party dependencies. Use synthetic/local data while the later security and
provider-adapter stages remain unimplemented.

## Run from a checkout

```bash
python -m unittest discover -s tests -v
python -m examples.durable_demo
python -m agentfabric --help
```

`make verify` and `make demo` are convenience commands. No model API key, external
database, account, or paid service is required. The example uses a separate SQLite
provider ledger and kills a child process after the provider commits a physical
effect. Recovery suspends that effect, reads the independent receipt, records an
explicit resolution, and finishes the remaining work without a second effect.

## Minimal program

```python
from agentfabric import Runtime, ToolRegistry

registry = ToolRegistry()
registry.register("double", "1", "pure", lambda ctx: ctx.inputs["number"] * 2)
registry.register("summarize", "1", "pure", lambda ctx: {"answer": ctx.outputs["calculate"]})

definition = {
    "schema_version": 1,
    "name": "example",
    "version": "1",
    "steps": [
        {"id": "calculate", "tool": "double", "version": "1", "kind": "pure"},
        {"id": "summary", "tool": "summarize", "version": "1", "kind": "pure"},
    ],
}

with Runtime("example.db", registry) as runtime:
    runtime.submit("local", "example-1", definition, {"number": 21})
    finished = runtime.run("local", "example-1")
    assert finished["steps"]["summary"]["result"] == {"answer": 42}
    assert runtime.replay("local", "example-1") == finished
```

Use a new run ID for an intentionally new operation, even when its parameters are
identical. Reusing the same run ID with different input or a changed definition is
an `IdentityConflict`. Equivalent JSON object-key order and omitted versus empty
default step args normalize identically. Numeric representations remain distinct:
`1`, `1.0`, and `true` are different inputs. Unicode scalar strings are preserved
without normalization. Surrogate code points are rejected in keys and values so
JSON copying cannot merge distinct Python keys or lose input. Nonfinite numbers,
nonstring object keys, Python subclasses/custom
objects, unsupported schema fields, and excessive payloads/depth are rejected.

Definitions contain 1–256 sequential steps. IDs, names and versions contain 1–128
ASCII letters, digits, dots, underscores or hyphens. The normalized definition,
inputs, each result and reconciliation evidence have independent 1 MiB JSON
limits; internal state may aggregate these values. Maximum public nesting is 64;
Python's integer conversion limit also applies. Large payloads are not a target
workload; external artifact references are a later extension.

## What is authoritative

`submit` persists a complete normalized definition and input before any tool call.
`run` accepts only the persisted run identity, not a replacement workflow object.
Every step selects a registered adapter by its committed name, version and kind.
Missing/mismatched bindings fail before persisting an intent. The registry cannot
silently replace an existing binding, and contexts/results are detached copies.

The registration contract trusts adapter authors to version changed behavior.
Version strings do not attest a code artifact or freeze a Python function across
deployments. `pure` means the adapter is safe to rerun without external effects;
the runtime does not inspect or sandbox arbitrary Python to establish that fact.
Use `effect` for any operation that might alter external state.

| Layer | Implemented responsibility |
| --- | --- |
| `codec.py` | Strict JSON, canonical identity, bounded versioned definitions |
| `state.py` | Pure reducer, legal event transitions, stable logical effect keys |
| `storage.py` | Ownership lock, SQLite transactions, history/projection integrity, checkpoints |
| `runtime.py` | Committed-definition dispatch, recovery, cancellation, explicit resolution |
| `__main__.py` | Local inspection, replay, events and checkpoint commands |

The journal is authoritative. Event insertion and state projection update commit
in one `BEGIN IMMEDIATE` transaction. Per-run sequence numbers advance from a
scalar row value, with a conditional predecessor check. A provider call never
runs inside a SQLite transaction. Hash chaining and replay detect inconsistent
history/projections; they are not authentication against a malicious database
administrator capable of rewriting all records and hashes.

## Recovery states

| Durable state at interruption | Next `run` behavior |
| --- | --- |
| No admitted run | Identical submission can create the run |
| Pending step with no intent | Dispatch may proceed after adapter checks |
| Running pure step | Persist `PureRecovered`, then rerun the pure adapter |
| Running effect with committed intent | Persist `EffectUncertain` and stop |
| Uncertain effect | Return uncertainty; do not dispatch it or its suffix |
| Committed successful step | Reuse recorded result; proceed only to eligible later work |
| Terminal run | Return recorded terminal state; do not reopen it |

An effect handler exception, invalid output, or missing durable completion does
not prove the operation failed remotely. An uncertain operation is not a successful
run and is not silently retried. Keys identify logical operations rather than
attempts and remain stable after confirmed nonapplication.

### Resolve with actual evidence

```python
with Runtime("example.db", registry) as runtime:
    state = runtime.run("local", "effect-run")
    pending = state["steps"]["external-step"]
    resolved = runtime.resolve_effect(
        "local", "effect-run", "external-step", pending["effect_key"],
        attempt=pending["attempt"],
        outcome="succeeded",
        result={"receipt": "the-provider-confirmed-receipt"},
        evidence={"source": "provider-ledger", "reference": "the-receipt-record"},
    )
```

The example above describes the version-2 reconciliation request; do not
manufacture a receipt. The caller must reliably establish the remote outcome and
bind it to the pending attempt number as well as the stable logical effect key.
Evidence is retained in the journal. The local trusted-operator API validates
identity, attempt and evidence shape, not the truth of an arbitrary external
claim. `succeeded` records a confirmed result; `failed`
records confirmed failure; `not_applied` permits a future attempt with the same
key. The latter two require `result=None`. A timeout or eventually consistent
"not found" is insufficient evidence of nonapplication.

S01 does not automatically redispatch an unknown effect under a provider-specific
idempotency policy. That requires a future adapter contract covering request
identity, key retention, parameter conflicts, result equivalence and late requests.

## Ownership, cancellation and data safety

One Runtime holds an advisory OS lock on the database inode until `close`, including
the duration of adapter calls. A second cooperating Runtime fails with `RuntimeBusy`.
Operational calls from another thread, a forked inherited instance, or reentrant
adapter callbacks are rejected. On Python `os.fork`, a registered child hook
automatically closes inherited owner descriptors and marks the inherited runtimes
closed, without invoking SQLite or unlocking the parent's ownership. Descriptor
registration/closure is synchronized with the fork hooks. A long-lived idle child
therefore cannot retain a stale owner lock after the parent closes or exits.
Child `close()` remains harmless, and a fresh child Runtime is blocked while the
parent still owns the database.

Cancellation is supported between synchronous dispatches. `run(max_steps=1)` lets
a caller advance one step before issuing `cancel`. An active Python callback is
not forcibly interrupted by this API. A cancellation request with an unresolved
effect leaves the run uncertain until reconciliation; it never erases the effect.
Confirmed success or nonapplication after cancellation cannot start later steps.
A confirmed failure terminates as failed, preserving the cancellation flag.

SQLite is configured and checked as rollback `DELETE`, `synchronous=EXTRA`, foreign
keys enabled and a one-second busy timeout. Raw SQLite clients must not bypass
the owner protocol. Keep the database on a supported local disk, not QNAP/NFS/SMB.
File permissions are restricted when creating the DB, but this is not encryption
or multi-user access control. Inputs, arguments, results and resolution evidence
are persisted in plaintext; arbitrary exception messages are excluded. Do not
store credentials or sensitive production data in this development reference.

Process-crash tests establish the tested SIGKILL behavior. They do not prove power
loss on every storage stack, backup/restore correctness, high availability,
malicious file protection, deployment-grade sandboxing, or a hardware durability
guarantee. Do not rename, replace, hard-link or copy a live database. There is no
retention/pruning or schema-upgrade path yet; the reconciliation format is schema
version 2 and prior database versions fail closed rather than being reinterpreted.

## Replay and checkpoints

`replay` checks sequence continuity, event hashes, legal transitions, identity and
the materialized projection. It invokes no adapters and appends no events.
`checkpoint(at_seq=k)` can capture a genuine historical prefix while later events
already exist. Default checkpoint replay validates the snapshot against replay of
that exact prefix, then reduces the nonempty suffix.

This costs O(history) validation and makes no checkpoint acceleration claim.
`replay(use_checkpoint=False)` deliberately verifies full journal history without
consulting optional snapshots; it never trusts a corrupted checkpoint. Ordinary
execution uses default validated-checkpoint replay and fails closed if a selected
checkpoint is inconsistent. A valid snapshot hash alone cannot establish truth.

## Evidence and what comes next

The test suite includes independent non-deduplicating provider ledgers, real child
process kills, injected transaction failures, conflicting identities, mutable
caller/context inputs, corrupted history/projections, historical checkpoints with
nonempty suffixes, forged snapshot digests, cancellation and ownership probes.
See the [audit and acceptance report](../reports/s01-audit.md) for exact revision
and validation evidence. The local benchmark keeps raw samples, environment and
durability settings; it is not a distributed load or live LLM benchmark.

Next backend work is S02 PostgreSQL scheduling with real concurrent processes,
atomic claims, database-time lease expiry, fencing, retry budgets and backpressure.
Governed capabilities, secure provider adapters and sandboxing follow in S03.
REST middleware and a frontend must expose those proven contracts when available;
they should not invent new state or recovery behavior in a presentation layer.
