"""Deterministic offline provider implementations for tests and demos."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from agentfabric.models import TaskDefinition


class ProviderStatus(StrEnum):
    SUCCEEDED = "succeeded"
    RETRYABLE_FAILURE = "retryable_failure"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class ProviderOutcome:
    status: ProviderStatus
    output: Mapping[str, Any] | None = None
    detail: str = ""

    @classmethod
    def succeeded(cls, output: Mapping[str, Any]) -> ProviderOutcome:
        return cls(ProviderStatus.SUCCEEDED, output)

    @classmethod
    def retryable(cls, detail: str) -> ProviderOutcome:
        return cls(ProviderStatus.RETRYABLE_FAILURE, detail=detail)

    @classmethod
    def failed(cls, detail: str) -> ProviderOutcome:
        return cls(ProviderStatus.FAILED, detail=detail)

    @classmethod
    def timed_out(cls, detail: str) -> ProviderOutcome:
        return cls(ProviderStatus.TIMED_OUT, detail=detail)

    @classmethod
    def uncertain(cls, detail: str) -> ProviderOutcome:
        return cls(ProviderStatus.UNCERTAIN, detail=detail)


class FakeProvider:
    """Returns a declared outcome sequence per task and records dispatches."""

    def __init__(self, outcomes: Mapping[str, tuple[ProviderOutcome, ...]]) -> None:
        self._outcomes = {task_id: list(sequence) for task_id, sequence in outcomes.items()}
        self.calls: list[str] = []

    def run(self, task: TaskDefinition) -> ProviderOutcome:
        self.calls.append(task.task_id)
        outcomes = self._outcomes.get(task.task_id, [])
        if not outcomes:
            return ProviderOutcome.failed("no scripted outcome")
        return outcomes.pop(0)
