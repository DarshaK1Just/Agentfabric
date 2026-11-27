# AgentFabric Engineering Instructions

## Scope and safety

- Work only in this repository unless a task explicitly names another source.
- Preserve unrelated edits. Never push, merge, deploy, publish, buy resources,
  or read/write credentials without explicit user authorization.
- Treat external repositories without a verified compatible license as
  reference-only. Do not copy their code, tests, datasets, or assets.
- Use clean-room implementations with provenance recorded in `docs/REUSE_AUDIT.md`.

## Engineering workflow

- Follow Plan → Implement → Test → Review → Fix → Retest → Document.
- Use Python 3.11 and `uv`; update `uv.lock` whenever dependency metadata
  changes. Do not add a runtime dependency without an architecture decision.
- Write a failing test before production code. Run Ruff, mypy, and pytest
  before reporting a stage complete.
- Keep default validation offline: no API keys, LLM services, Docker daemon,
  database, or network access should be required by unit tests.

## Architecture boundaries

- S00 establishes only the engineering foundation.
- S01 owns deterministic execution/replay contracts. Preserve its provider-free
  replay and fail-closed incomplete-effect semantics.
- S02 owns distributed scheduling, durable state, leases, and recovery.
- S03 owns model/MCP integrations and isolated tool execution.
- Later stages must not bypass governance, provenance, or reproducibility.

## Documentation

- Update `STATUS.md` and the relevant stage report with actual commands,
  outcomes, failures, and limitations.
- Record material architecture decisions in `docs/adr/`.
