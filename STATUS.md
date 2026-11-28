# AgentFabric Status

## Current stage

S02 — PostgreSQL scheduling, leases, and recovery: **IN PROGRESS; NOT READY
FOR INDEPENDENT ACCEPTANCE**. S01 was independently accepted for
`c6a6d9e14f9a268173780f90b557d6d600a5b316`; the SHA-keyed PASS result and
command evidence are in `../AgentFabric-QA/handoffs/results/`.

The current S02 vertical slice has real PostgreSQL coverage for queue claims,
database-time leases/fences, bounded retry scheduling, durable outbox facts,
and subprocess interruption. It has not yet satisfied the S02 acceptance gate:
it is not wired into the S01 runtime port, does not yet have an automated
database-restart test, and awaits independent QA on a committed SHA.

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

S01 establishes local SQLite durability only; it does not establish
multi-worker ownership, leases, fencing, or exactly-once external effects.
S03 remains blocked until S02 has a committed SHA, a fresh independent PASS
verdict, and the remaining restart/runtime-integration acceptance evidence.
