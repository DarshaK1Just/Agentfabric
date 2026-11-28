# AgentFabric Status

## Current stage

S01 — Critical Correctness Closure: **PENDING INDEPENDENT DK ACCEPTANCE**.
DK rejected `69950a1` after reproducing P0/P1 correctness defects. Correction
commit `59b05173b3ceb40875c26de90465f6e0b5a754f6` has passed the complete local
gate (42 tests, Ruff, strict mypy, locked sync, demo, benchmark). The correction
is awaiting a fresh independent review; S02 remains blocked.

## Verified baseline

- Repository began as an unborn Git repository; work is isolated on
  `codex/s00-engineering-foundation`.
- Local tooling uses uv 0.13.10 and a uv-managed CPython 3.11.18 virtual
  environment.
- Docker daemon was reachable during S00 discovery, but no container was
  started and Docker is not a test dependency.
- S01 uses only Python standard-library runtime dependencies; its default suite
  is offline and uses deterministic fakes.

## Boundary

Do not begin S02 until DK independently validates `59b0517` and a lease/fencing
specification, PostgreSQL/outbox boundary, and distributed fault-injection
acceptance plan are approved. S01 establishes local SQLite durability only; it
does not establish multi-worker ownership, leases, fencing, or exactly-once
external effects.
