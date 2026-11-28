# AgentFabric Status

## Current stage

S01 — Critical Correctness Closure: **PENDING INDEPENDENT DK ACCEPTANCE**.
DK rejected `69950a1` after reproducing P0/P1 correctness defects. Correction
DK rejected `bcd9495` on a new terminal-recovery crash boundary. Correction
commit `c51593f61362eec564f1bb31512f06372a25ef17` has passed the complete local
gate (50 tests, Ruff, strict mypy, locked sync, demo, and DK's new
SHA-specific probe). The correction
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

Do not begin S02 until DK independently validates the current post-`c51593f`
HEAD and a lease/fencing
specification, PostgreSQL/outbox boundary, and distributed fault-injection
acceptance plan are approved. S01 establishes local SQLite durability only; it
does not establish multi-worker ownership, leases, fencing, or exactly-once
external effects.
