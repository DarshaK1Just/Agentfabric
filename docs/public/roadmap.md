# Roadmap and acceptance gates

**Status:** Target implementation sequence. This branch includes the local S01 reference runtime and its acceptance suite. See [S01 runtime](s01-runtime.md) and the [backend audit](../reports/s01-audit.md) for revision-specific evidence. S02–S08 are not completed by this delivery.

[Back to README](../../README.md)

| Stage | Engineering deliverables | Exit evidence |
| --- | --- | --- |
| S00 | Reproducible Python environment, architecture, provenance audit, threat model and CI foundation | Locked install, smoke test, architecture and reuse review |
| S01 | Versioned definitions, legal state transitions, transactional SQLite journal, checkpoints, idempotent admission, replay and uncertain-effect handling | Property tests, real subprocess crashes, conflicting definition/input rejection, validated checkpoint equivalence, independent SHA-keyed acceptance |
| S02 | PostgreSQL durable scheduling, atomic claims, leases, heartbeats, fencing, retries and backpressure | Real concurrent processes, lease expiry and stale-write probes, SIGKILL recovery and isolation/contended workloads |
| S03 | Provider adapters, MCP interoperability, scoped permissions, sandbox and resource enforcement | Adversarial authorization and isolation tests; effect safety and bounded resource use |
| S04 | Versioned task environments, verifiers, failure attribution and adaptive policy experiments | Held-out paired trials, quality criterion, cost accounting and reproducible comparison |
| S05 | Synthetic software engineering, incident investigation and financial workflows | Executable verified outcomes, provenance and deterministic domain checks |
| S06 | Profiling, long histories, load and fault campaigns | Repeated measured latency, saturation and end-to-end recovery; 1,000+ in-flight simulated-workflow objective evaluated |
| S07 | API, SDK, telemetry, CI, container builds and deployment design | Clean-environment demo, documented versioned interfaces, health/recovery and operations checks |
| S08 | Research report, security audit, licensing/provenance review and release | Independently reproducible source, artifacts and results; explicit release decision and limitations |

## Acceptance discipline

Each milestone defines invariants, non-goals, failure cases and executable gates before implementation. A single implementation owner works against the canonical revision. Independent reviewers validate the exact commit in an isolated checkout and attach actual commands, results and reproduced defects. Corrective changes require regression coverage and fresh review.

No unresolved critical correctness or security defect may pass a gate. Documentation must distinguish implemented, experimental and planned components. Benchmark regressions need investigation under matched conditions; do not remove safety checks to manufacture faster numbers.

The release review excludes secrets, private data, employer source and restricted assessment artifacts. Local history is not automatically public history. Publish only reviewed files or a reviewed source snapshot with explicit authorization.
