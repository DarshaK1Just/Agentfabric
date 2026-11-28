# AgentFabric backend audit and S01 delivery

**Review date:** 28 November 2026.
**Public base:** `0bc708199657ab91d065edc7ff058562e8e66ea3`.
**Scope:** Local backend prepared for publication; architecture-to-code audit and adversarial S01 validation.

## Executive finding

At the public base, AgentFabric is an architecture/research package. Its tracked
tree consists of README, four public Markdown documents and three illustrations.
There is no runtime, test suite, package configuration, executable demo or measured
benchmark artifact. The README discloses this accurately. There is therefore no
public runtime to call broken, fast, scalable or production-ready at that revision.

Prior context mentions a separate local prototype and unresolved recovery defects.
That source and its claimed measurements are unavailable in this workspace. This
branch is an original implementation of the published contracts; it does not claim
to repair, certify or publish the unavailable local revision.

The largest project risk was a gap between architecture and reproducible evidence.
This delivery closes a bounded part of that gap: an executable local runtime with
durable identity, atomic history/state, replay, uncertain-effect handling and real
process-failure tests. Distribution, governed external execution and adaptive
policies remain work to implement and independently validate.

## What the project actually targets

The target is durable infrastructure around long-running agent workflows. A model
proposes actions, while deterministic infrastructure owns definition identity,
authorization, execution state, effects, recovery and evidence. An independent
evaluation plane measures verified outcomes and can assess later policy changes.

It is materially more than a chat endpoint or a graph of prompts. The distinguishing
engineering questions are whether authorized work survives failure coherently,
whether uncertain effects remain visible, and whether claimed improvements are
measured against reproducible controls.

| Target in public docs | Public base evidence | This delivery | Still required |
| --- | --- | --- | --- |
| Committed definitions and idempotent admission | Design only | Strict normalized definitions/input and scoped identity conflicts | Artifact-level adapter provenance/version migrations |
| Transactional event journal and state | Design only | SQLite transactions, scalar sequences, reducer and projection checks | PostgreSQL implementation and migration contracts |
| Replay and validated checkpoints | Design only | Full replay and historical-prefix checkpoint validation | Measured acceleration for long histories |
| Recoverable external actions | Design only | Intent before dispatch, explicit uncertainty, evidence-bound local resolution | Provider-specific safe retries, authenticated resolution, cancellation of external work |
| Distributed workers and fencing | Design only | Explicitly excluded | Real processes, lease/epoch checks, database-time expiry, stale result rejection |
| Capabilities, budgets and isolation | Design only | Trusted explicit versioned adapter registry | Tenant identity, policy enforcement, sandbox, resource bounds, credential handling |
| 1,000+ in-flight workflows | Target only | No achievement claim | Overlapping multi-worker workload, queue/resource/fault evidence |
| 25% lower cost per verified success | Target only | No achievement claim | Fixed baseline, held-out paired tasks, verifier, full cost denominator |
| Complete backend/API/frontend | Roadmap only | Local Python API and CLI | Distributed/governed backend, service middleware, authenticated operational UI |

## Serious failure modes and how they are addressed

The severities below describe the impact if the implementation allowed the failure;
they are not invented findings against nonexistent base runtime code.

| Priority | Failure mode | Structural solution in S01 | Observable acceptance |
| --- | --- | --- | --- |
| P0 | Retry with a changed definition/input executes a different operation | Immutable canonical admission and run-only execution API | Conflict before call; committed content and history unchanged |
| P0 | Tool acts before durable intent | EffectIntent transition commits before invoking adapter | Real kills before/inside/after intent; no unjournaled effect |
| P0 | Remote effect succeeds but completion is lost, then restart repeats it | Outstanding intent becomes uncertain and blocks dispatch | Independent non-deduplicating ledger retains one physical effect |
| P0 | Recovery itself crashes while recording uncertainty | Original intent remains sufficient to suspend on every restart | Kills inside and after the uncertainty transaction |
| P0 | Event committed without matching state, or vice versa | Event/projection/sequence advance in one short transaction | Triggered rollback and process kill between writes |
| P0 | Two local runners both dispatch outside SQLite transactions | Runtime-lifetime inode lock, reentrancy/thread/fork checks | Second owner rejected; ownership released after death, preserved after child cleanup |
| P1 | Forged snapshot has a valid checksum but false history | Reconstruct its historical prefix and compare full snapshot | Tamper state and recompute digest; detect before suffix dispatch |
| P1 | Handler mutation rewrites input or recorded results | Detached definitions, inputs, context and results | Mutated originals and nested context cannot alter replay |
| P1 | Missing adapter strands safe work as uncertain | Exact name/version/kind preflight before start/intent | No new event or provider call on mismatch |
| P1 | Cancellation erases an unknown remote operation | Preserve uncertainty and cancellation flag until resolution | No suffix dispatch after success/nonapplication resolution |
| P1 | Invalid resolution changes state | Validate full evidence/key/outcome before recovery writes | Wrong key, evidence, duplicate resolution leave history unchanged |
| P1 | Tool output or exception leaks into an unsafe retry decision | Pure failure versus uncertain effect; bounded JSON output; category-only errors | Serialization and post-effect persistence failures do not redispatch |

During implementation, strict-JSON regression tests also exposed custom Python
objects/key subclasses passing equality checks before normalization. Validation
now precedes those comparisons. A test initially requiring child `close()` to
raise was corrected after reviewing the intended cleanup contract: safe detachment
is allowed, but the parent's ownership must remain intact. That was an expectation
clarification, not an observed duplicate-dispatch defect.

The fresh independent review of `d848a9e3ee31588d4b9258dd0f8ab86a16ae3cee`
then found three concrete defects that the initial passing suite missed:

| Finding | Reproduction before correction | Correction and regression |
| --- | --- | --- |
| Mutable reconciliation payload | A deterministic second-thread mutation after reduction made committed event content differ from the state projection; replay raised IntegrityError | Snapshot public result/evidence and snapshot each internal event once before reduction, hash and encoding; verify original evidence/result survive caller mutation |
| Surrogate Unicode key aliasing | Two different Python keys encoded as the same JSON surrogate escape and copied into one key, losing data | Reject surrogate code points in keys/strings; keep Unicode scalar text lossless; test valid astral characters remain supported |
| Inherited owner descriptor liveness | An idle forked child kept flock alive after the original owner closed, blocking a fresh owner | Synchronized Python fork hooks detach inherited owner FDs without SQLite calls or unlocking parent; keep child alive while proving a new owner can open after parent close |

All three have deterministic tests observed failing on the original implementation
before correction. The independent acceptance artifact identifies the corrected
tested source revision and final verdict. This is why initial test counts were
not treated as a release decision.

## Research used to establish the contracts

These are public primary sources. Their guarantees do not transfer to AgentFabric.
The implementation choices below are engineering inferences from their boundaries.

1. [Temporal workflow definitions](https://docs.temporal.io/workflow-definition)
   require deterministic command sequencing for replay and describe code-versioning
   constraints. S01 persists a small declarative plan and recorded results; it does
   not attempt deterministic re-execution of arbitrary workflow Python.
2. [Temporal activity definitions](https://docs.temporal.io/activity-definition)
   explain that a worker can finish an external operation before its completion is
   recorded, leading to another attempt. Receiver-side idempotency is a separate
   contract. S01 conservatively suspends unknown effects instead of making a
   blanket exactly-once promise.
3. [AWS idempotent API design](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/)
   distinguishes caller intent from matching request parameters and rejects reused
   identifiers with changed parameters. S01 binds both identity and content and
   keeps effect identity stable across explicitly permitted attempts.
4. [SQLite transaction semantics](https://sqlite.org/lang_transaction.html) and
   [synchronization settings](https://sqlite.org/pragma.html#pragma_synchronous)
   inform the short transaction and rollback DELETE/EXTRA configuration. SQLite
   serializes writes; the additional runtime owner lock protects out-of-transaction
   dispatch. SIGKILL evidence does not establish physical power-loss guarantees.
5. [SQLite WAL documentation](https://sqlite.org/wal.html) documents operational
   constraints and a WAL-reset race fixed in 3.51.3, with named backports. This
   baseline does not need WAL's concurrency tradeoffs; it reports its actual linked
   SQLite version and checks the selected durability settings.
6. [Styx, original paper revision v4, section 7.5](https://arxiv.org/html/2312.06893v4)
   explicitly assumes external idempotency for its external-call discussion.
   [Beldi's publication](https://www.usenix.org/conference/osdi20/presentation/zhang-haoran)
   also concerns a specified fault-tolerant programming/storage model. Neither
   provides a guarantee for an unrelated SQLite commit followed by arbitrary HTTP.

## Design choices and practical limits

- **Sequential declarative workflows:** bounds S01's state space and makes replay
  checkable. Parallel branches and dynamic workflow migration are absent.
- **Local SQLite before PostgreSQL:** follows the published roadmap and proves the
  failure semantics before introducing distributed ownership.
- **No automatic uncertain-effect retry:** prioritizes correct reporting over a
  superficial completion rate. Operator/provider evidence is required to proceed.
- **Checkpoints validate history:** deliberately pays O(history) cost. A fast but
  unverified snapshot load is not equivalent to validated recovery.
- **Trusted adapters and operators:** no sandbox, tenant authentication, service
  authorization or verification of the truth of arbitrary reconciliation evidence.
- **Synchronous cancellation:** prevents later dispatch between calls; it cannot
  interrupt an arbitrary active Python function.
- **Version labels:** exact committed adapter labels are enforced; immutable code
  artifact attestation and compatibility migration remain later work.
- **Plaintext local state:** synthetic inputs only; no encryption/secret management,
  retention/pruning, backup/restore certification or network filesystem support.

These constraints prevent S01 from being presented as the complete or production
backend. They are explicit boundaries for the next development gates.

## Verification record

The implementation suite, real-crash demo, local benchmark and independent
revision review are separate checks. Exact commands and revision-specific results
are recorded in [S01 acceptance](s01-acceptance.md). The reviewed source is
`730b9fe82e8cc0fa483f8c9f81620481549b02b9`: 104 tests passed independently on Python
3.12.14 and 3.13.5, with no unresolved critical/important findings identified within
the S01 scope. The real-crash demo and offline wheel installation also passed.
A passing test
count alone does not certify untested reliability, security or scale.

The benchmark measures sequential synthetic local workflows. It records admission,
execution, full replay and validated-checkpoint replay separately, with raw samples
and environment/durability metadata. There was no executable base benchmark, so
there is no valid before/after speedup or cost-reduction percentage to report.
The retained clean-source baseline contains 300 sequential three-step successes,
with admission/execution p50 18.418 ms and p99 24.296 ms on the observed ext4
workspace mount. It does not establish overlapping-workflow capacity.

## Next backend delivery and its release gate

S02 should add a PostgreSQL store/scheduler behind an explicit persistence boundary,
keeping S01 as a reference oracle. Queue work transactionally; claim eligible tasks
with short row-locking transactions; use database-time leases and increasing epochs;
condition heartbeat, completion and resolution writes on current ownership. Calls
remain outside transactions. Fencing rejects stale writes, but cannot undo a remote
request already sent; retain the uncertain-effect protocol.

Before advancing to S03, independently demonstrate competing worker processes,
crashed workers, expired leases, stale completion rejection, contention, cancellation,
retry budgets, queue overload/backpressure, fairness and no cross-run state leakage.
Keep unresolved P0/P1 defects blocking. Do not add Redis or a broker until measured
contention and queue behavior justify the added consistency boundary.

S03 should establish authenticated identities and capabilities at dispatch, scoped
credentials, provider request/result schemas, safe retry/reconciliation contracts,
sandbox execution and resource budgets. Service middleware should reuse those
contracts for admission, status, cancellation, resolution and audit access. Only
then can a frontend truthfully expose operational controls for real workloads.

The eventual release should include source, versioned interfaces and migrations,
independent acceptance, raw reproducible results, recovery/backup runbooks, a threat
model, deployment instructions, licensing/provenance decisions and explicit known
limits. A polished README or dashboard cannot substitute for those deliverables.
