"""Typed, versioned data contracts for the deterministic S01 runtime."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class WorkflowState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"
    NEEDS_RECONCILIATION = "needs_reconciliation"


class TaskState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"
    UNCERTAIN = "uncertain"


class TaskKind(StrEnum):
    MODEL = "model"
    TOOL = "tool"


class EventType(StrEnum):
    WORKFLOW_STARTED = "workflow_started"
    TASK_STARTED = "task_started"
    TASK_SUCCEEDED = "task_succeeded"
    TASK_RETRY_SCHEDULED = "task_retry_scheduled"
    TASK_FAILED = "task_failed"
    TASK_TIMED_OUT = "task_timed_out"
    TASK_UNCERTAIN = "task_uncertain"
    EFFECT_INTENDED = "effect_intended"
    EFFECT_COMPLETED = "effect_completed"
    WORKFLOW_SUCCEEDED = "workflow_succeeded"
    WORKFLOW_FAILED = "workflow_failed"
    WORKFLOW_CANCELED = "workflow_canceled"
    WORKFLOW_NEEDS_RECONCILIATION = "workflow_needs_reconciliation"


class TransitionError(ValueError):
    """Raised when an event violates the durable state-machine contract."""


@dataclass(frozen=True, slots=True)
class TaskDefinition:
    task_id: str
    kind: TaskKind
    input: Mapping[str, Any]
    max_attempts: int = 1
    external: bool = False

    def __post_init__(self) -> None:
        if not self.task_id:
            raise ValueError("task_id is required")
        if not isinstance(self.input, Mapping):
            raise ValueError("task input must be a mapping")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        if self.external and self.kind is not TaskKind.TOOL:
            raise ValueError("only tool tasks can be external")

    def to_payload(self) -> dict[str, Any]:
        return {
            "external": self.external,
            "input": dict(self.input),
            "kind": self.kind.value,
            "max_attempts": self.max_attempts,
            "task_id": self.task_id,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> TaskDefinition:
        return cls(
            task_id=str(payload["task_id"]),
            kind=TaskKind(str(payload["kind"])),
            input=payload["input"],
            max_attempts=int(payload["max_attempts"]),
            external=bool(payload["external"]),
        )


@dataclass(frozen=True, slots=True)
class WorkflowDefinition:
    workflow_type: str
    version: str
    tasks: tuple[TaskDefinition, ...]

    def __post_init__(self) -> None:
        if not self.workflow_type or not self.version:
            raise ValueError("workflow_type and version are required")
        task_ids = [task.task_id for task in self.tasks]
        if len(task_ids) > 128:
            raise ValueError("workflow supports at most 128 tasks")
        if len(task_ids) != len(set(task_ids)):
            raise ValueError("task ids must be unique")

    def to_payload(self) -> dict[str, Any]:
        return {
            "tasks": [task.to_payload() for task in self.tasks],
            "version": self.version,
            "workflow_type": self.workflow_type,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> WorkflowDefinition:
        tasks = payload["tasks"]
        if not isinstance(tasks, list):
            raise ValueError("workflow tasks must be a list")
        return cls(
            workflow_type=str(payload["workflow_type"]),
            version=str(payload["version"]),
            tasks=tuple(TaskDefinition.from_payload(task) for task in tasks),
        )


@dataclass(frozen=True, slots=True)
class Event:
    logical_time: int
    type: EventType
    task_id: str | None
    payload: Mapping[str, Any]
    version: int = 1

    def __post_init__(self) -> None:
        if self.logical_time < 1:
            raise ValueError("logical_time must be positive")
        if self.version != 1:
            raise ValueError("unsupported event version")

    def to_json(self) -> str:
        return json.dumps(
            {
                "logical_time": self.logical_time,
                "payload": self.payload,
                "task_id": self.task_id,
                "type": self.type.value,
                "version": self.version,
            },
            separators=(",", ":"),
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str) -> Event:
        value = json.loads(raw)
        return cls(
            logical_time=value["logical_time"],
            type=EventType(value["type"]),
            task_id=value["task_id"],
            payload=value["payload"],
            version=value["version"],
        )
