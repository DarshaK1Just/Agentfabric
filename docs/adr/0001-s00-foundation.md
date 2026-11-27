# ADR 0001: Use uv-managed Python 3.11 and a minimal offline package

## Status

Accepted — 2026-11-27.

## Context

AgentFabric starts without code or an existing dependency policy. The host has
Python 3.11.0rc1 but no `pip`; a reproducible stable interpreter and locked
toolchain are required before runtime work begins.

## Decision

Use uv 0.13.10 installed locally in the ignored `.tools/uv` directory. Use a
uv-managed CPython 3.11.18 interpreter for `.venv`, constrain the package to
`>=3.11,<3.12`, and commit `uv.lock`. Keep production dependencies empty and
validate a pure metadata smoke contract with Ruff, mypy, pytest, and Hypothesis.

## Consequences

This makes S00 repeatable without relying on the host Python's `pip` or release
candidate status. It adds `uv` as a required developer/CI bootstrap tool and
defers every runtime library choice to the stage that owns its design.
