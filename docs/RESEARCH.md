# Research Notes and Evidence Policy

## S00 sources

- Context7 query against `/astral-sh/uv` on 2026-11-27: use `uv sync --locked`
  to install a locked project and `uv run` for project tools; use a development
  dependency group for pytest/mypy-like tooling. The CI workflow follows this
  guidance.
- GitHub metadata verified that all six specified `DarshaK1Just` repositories
  are public and use `main` as their default branch. Code evidence is recorded
  in `REUSE_AUDIT.md` with immutable inspected commit IDs.
- SciSpace targeted search on lease protocols identified Bauwens, Myter, and
  Gonzalez Boix, [*Constraining the eventual in eventual consistency*](https://scispace.com/papers/constraining-the-eventual-in-eventual-consistency-h6zh672nb0?utm_source=chatgpt&utm_medium=tool)
  (EuroSys 2018). Its leasing model reinforces the need to reject stale or
  expired work; it does not select AgentFabric's S02 protocol, which requires
  a dedicated ADR and fault-injection evidence.

## Research discipline for later stages

- Cite primary papers, standards, and vendor documentation in every benchmark
  or protocol decision. Record the exact version, dataset hash, seed, command,
  environment, and raw result location.
- Use SciSpace only for targeted questions that inform a concrete ADR, such as
  event-sourcing replay semantics, distributed lease fencing, capability
  sandboxing, or evaluation methodology. Record the question, selected paper,
  limits, and resulting decision; a paper does not substitute for a local test.
- Separate observed measurements from hypotheses. Do not report a security,
  performance, or reliability claim without a reproducible experiment.

## Open research questions

1. Which event and snapshot format enables replay across runtime versions?
2. What fencing-token and lease-expiry semantics prevent duplicate external
   effects under network partitions?
3. Which isolation boundary is adequate for tool code at each trust level?
4. How should adaptive policy evaluation distinguish genuine improvement from
   leakage, nonstationarity, and evaluator gaming?
