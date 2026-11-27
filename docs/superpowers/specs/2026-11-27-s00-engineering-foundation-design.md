# S00 Engineering Foundation Design

## Intent

Create a small, reproducible Python foundation for AgentFabric. It must be
safe to run without network credentials, make its scope and future interfaces
explicit, and preserve evidence for later research and engineering stages.

## Goals

- Pin the project to Python 3.11 through `uv`, with a committed lockfile.
- Provide a `src/agentfabric` package and an offline smoke-test surface.
- Enforce formatting/linting, strict static typing, unit/property testing, and
  local CI-equivalent commands.
- Record the staged architecture, clean-room reuse decision, research sources,
  threat model, current status, and S00 evidence.

## Non-goals

- No execution runtime, scheduler, database, LLM/provider adapter, MCP client,
  sandbox executor, persistence layer, benchmark claim, external service, or
  deployment is introduced in S00.
- No code is copied from the audited repositories; missing licenses make them
  reference-only until their owners provide a compatible license.

## Approach

Use a single pure-Python `runtime_contract` module with a versioned immutable
metadata object. It proves package installation and deterministic local
behavior without pre-committing an S01 runtime API. Use `uv` dependency groups
for development tools, `.python-version` for interpreter selection, and a
GitHub Actions workflow that runs only the same offline checks used locally.

Alternatives rejected:

1. Start with a framework or agent SDK: this would lock in provider and
   scheduler choices before S01's deterministic replay contract exists.
2. Vendor code from the audited repositories: all six examined repositories
   lack a detected license file, so reuse would be legally and operationally
   unsafe.
3. Add Docker or a database now: Docker is available, but neither is required
   to validate the S00 package and both enlarge the attack and dependency
   surface prematurely.

## Constraints

- Python 3.11 only for this stage.
- Runtime dependencies remain empty; development dependencies are pinned by
  `uv.lock`.
- Smoke tests cannot require network, API keys, a daemon, or a Docker image.
- CI uses immutable action references and `uv sync --locked`.
- S00 ends before S01 implementation.

## Acceptance evidence

`uv lock`, `uv sync --locked`, Ruff, mypy, pytest, and the Hypothesis-backed
property test must all run successfully. The evidence and any limitations are
recorded in `reports/stage-00.md` and `STATUS.md`.
