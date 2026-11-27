"""Offline, deterministic metadata for the S00 engineering foundation."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RuntimeContract:
    """Describe the intentionally minimal contract established during S00."""

    project: str
    stage: str
    python_requires: str


def runtime_contract() -> RuntimeContract:
    """Return the stable S00 package identity without I/O or external state."""

    return RuntimeContract(
        project="agentfabric",
        stage="S00",
        python_requires=">=3.11,<3.12",
    )
