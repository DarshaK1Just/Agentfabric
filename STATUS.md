# AgentFabric Status

## Current stage

S01 — Deterministic Runtime MVP: PASS (self-verified). Evidence, measured
results, limitations, and S02 acceptance requirements are in
`reports/stage-01.md`. Independent DK acceptance is pending because no sibling
QA directory was present.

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

Do not begin S02 until the S01 event contract receives independent review and a
lease/fencing specification, PostgreSQL/outbox boundary, and fault-injection
acceptance plan are approved.
