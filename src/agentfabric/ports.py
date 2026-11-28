"""Ports that keep runtime semantics independent of persistence and providers."""

from __future__ import annotations

from typing import Protocol

from agentfabric.fakes import ProviderOutcome
from agentfabric.models import Event, TaskDefinition
from agentfabric.replay import WorkflowSnapshot


class Journal(Protocol):
    """Durable event and checkpoint storage used by the runtime."""

    def create(
        self,
        idempotency_key: str,
        workflow_id: str,
        event: Event,
        checkpoint: WorkflowSnapshot,
        fingerprint: str | None = None,
    ) -> str: ...

    def append(self, workflow_id: str, event: Event, checkpoint: WorkflowSnapshot) -> None: ...

    def events(self, workflow_id: str) -> tuple[Event, ...]: ...

    def checkpoint(self, workflow_id: str) -> WorkflowSnapshot | None: ...

    def next_logical_time(self, workflow_id: str) -> int: ...


class Provider(Protocol):
    """Execution boundary; implementations may be model or tool adapters later."""

    def run(self, task: TaskDefinition) -> ProviderOutcome: ...
