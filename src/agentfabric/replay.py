"""Pure provider-free event replay for the S01 workflow state machines."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from agentfabric.models import Event, EventType, TaskState, TransitionError, WorkflowState

CHECKPOINT_VERSION = 1


@dataclass(frozen=True, slots=True)
class WorkflowSnapshot:
    workflow_id: str
    logical_time: int
    workflow_state: WorkflowState
    task_states: Mapping[str, TaskState]
    outputs: Mapping[str, Mapping[str, Any]]
    attempts: Mapping[str, int]

    @classmethod
    def new(cls, workflow_id: str, task_ids: tuple[str, ...]) -> WorkflowSnapshot:
        return cls(
            workflow_id=workflow_id,
            logical_time=0,
            workflow_state=WorkflowState.PENDING,
            task_states={task_id: TaskState.PENDING for task_id in task_ids},
            outputs={},
            attempts={task_id: 0 for task_id in task_ids},
        )

    def to_json(self) -> str:
        return json.dumps(
            {
                "attempts": self.attempts,
                "outputs": self.outputs,
                "logical_time": self.logical_time,
                "task_states": {key: value.value for key, value in self.task_states.items()},
                "version": CHECKPOINT_VERSION,
                "workflow_id": self.workflow_id,
                "workflow_state": self.workflow_state.value,
            },
            separators=(",", ":"),
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str) -> WorkflowSnapshot:
        value = json.loads(raw)
        version = value.get("version", CHECKPOINT_VERSION)
        if type(version) is not int or version != CHECKPOINT_VERSION:
            raise ValueError(f"unsupported checkpoint version: {version!r}")
        return cls(
            workflow_id=value["workflow_id"],
            logical_time=int(value.get("logical_time", 0)),
            workflow_state=WorkflowState(value["workflow_state"]),
            task_states={key: TaskState(state) for key, state in value["task_states"].items()},
            outputs=value["outputs"],
            attempts=value["attempts"],
        )


def _replace(
    snapshot: WorkflowSnapshot,
    *,
    workflow_state: WorkflowState | None = None,
    task_states: Mapping[str, TaskState] | None = None,
    outputs: Mapping[str, Mapping[str, Any]] | None = None,
    attempts: Mapping[str, int] | None = None,
    logical_time: int | None = None,
) -> WorkflowSnapshot:
    return WorkflowSnapshot(
        workflow_id=snapshot.workflow_id,
        logical_time=snapshot.logical_time if logical_time is None else logical_time,
        workflow_state=workflow_state or snapshot.workflow_state,
        task_states=snapshot.task_states if task_states is None else task_states,
        outputs=snapshot.outputs if outputs is None else outputs,
        attempts=snapshot.attempts if attempts is None else attempts,
    )


def _task(snapshot: WorkflowSnapshot, event: Event) -> str:
    if event.task_id is None or event.task_id not in snapshot.task_states:
        raise TransitionError(f"{event.type.value} requires a known task")
    return event.task_id


def _applied(
    snapshot: WorkflowSnapshot,
    event: Event,
    *,
    workflow_state: WorkflowState | None = None,
    task_states: Mapping[str, TaskState] | None = None,
    outputs: Mapping[str, Mapping[str, Any]] | None = None,
    attempts: Mapping[str, int] | None = None,
) -> WorkflowSnapshot:
    return _replace(
        snapshot,
        logical_time=event.logical_time,
        workflow_state=workflow_state,
        task_states=task_states,
        outputs=outputs,
        attempts=attempts,
    )


def apply_event(snapshot: WorkflowSnapshot, event: Event) -> WorkflowSnapshot:
    """Apply one event, rejecting illegal transitions rather than repairing them."""

    if event.type is EventType.WORKFLOW_STARTED:
        if snapshot.workflow_state is not WorkflowState.PENDING:
            raise TransitionError("workflow_started requires pending workflow")
        expected = tuple(event.payload.get("task_ids", ()))
        if expected != tuple(snapshot.task_states):
            raise TransitionError("workflow_started task ids do not match definition")
        return _applied(snapshot, event, workflow_state=WorkflowState.RUNNING)

    if event.type is EventType.WORKFLOW_CANCELED:
        if snapshot.workflow_state is not WorkflowState.RUNNING:
            raise TransitionError("workflow_canceled requires running workflow")
        return _applied(snapshot, event, workflow_state=WorkflowState.CANCELED)

    if event.type is EventType.WORKFLOW_NEEDS_RECONCILIATION:
        if snapshot.workflow_state is not WorkflowState.RUNNING:
            raise TransitionError("workflow_needs_reconciliation requires running workflow")
        if not any(state is TaskState.UNCERTAIN for state in snapshot.task_states.values()):
            raise TransitionError("workflow_needs_reconciliation requires uncertain task")
        return _applied(snapshot, event, workflow_state=WorkflowState.NEEDS_RECONCILIATION)

    if event.type in {EventType.WORKFLOW_SUCCEEDED, EventType.WORKFLOW_FAILED}:
        if snapshot.workflow_state is not WorkflowState.RUNNING:
            raise TransitionError(f"{event.type.value} requires running workflow")
        if event.type is EventType.WORKFLOW_SUCCEEDED and any(
            state is not TaskState.SUCCEEDED for state in snapshot.task_states.values()
        ):
            raise TransitionError("workflow_succeeded requires every task to succeed")
        state = (
            WorkflowState.SUCCEEDED
            if event.type is EventType.WORKFLOW_SUCCEEDED
            else WorkflowState.FAILED
        )
        return _applied(snapshot, event, workflow_state=state)

    task_id = _task(snapshot, event)
    if snapshot.workflow_state is not WorkflowState.RUNNING:
        raise TransitionError(f"{event.type.value} requires running workflow")
    task_states = dict(snapshot.task_states)
    attempts = dict(snapshot.attempts)
    outputs = dict(snapshot.outputs)

    if event.type is EventType.TASK_STARTED:
        if task_states[task_id] is not TaskState.PENDING:
            raise TransitionError("task_started requires pending task")
        task_states[task_id] = TaskState.RUNNING
        attempts[task_id] = int(event.payload["attempt"])
    elif event.type is EventType.TASK_RETRY_SCHEDULED:
        if task_states[task_id] is not TaskState.RUNNING:
            raise TransitionError("task_retry_scheduled requires running task")
        task_states[task_id] = TaskState.PENDING
    elif event.type is EventType.TASK_SUCCEEDED:
        if task_states[task_id] is not TaskState.RUNNING:
            raise TransitionError("task_succeeded requires running task")
        task_states[task_id] = TaskState.SUCCEEDED
        output = event.payload.get("output")
        if not isinstance(output, dict):
            raise TransitionError("task_succeeded requires object output")
        outputs[task_id] = output
    elif event.type in {EventType.TASK_FAILED, EventType.TASK_TIMED_OUT}:
        if task_states[task_id] is not TaskState.RUNNING:
            raise TransitionError(f"{event.type.value} requires running task")
        task_states[task_id] = TaskState.FAILED
    elif event.type is EventType.TASK_UNCERTAIN:
        if task_states[task_id] is not TaskState.RUNNING:
            raise TransitionError("task_uncertain requires running task")
        task_states[task_id] = TaskState.UNCERTAIN
    elif event.type in {EventType.EFFECT_INTENDED, EventType.EFFECT_COMPLETED}:
        if task_states[task_id] is not TaskState.RUNNING:
            raise TransitionError(f"{event.type.value} requires running task")
    else:
        raise TransitionError(f"unsupported event {event.type.value}")
    return _applied(
        snapshot,
        event,
        task_states=task_states,
        outputs=outputs,
        attempts=attempts,
    )


def replay(workflow_id: str, events: Iterable[Event]) -> WorkflowSnapshot:
    """Reconstruct a workflow only from ordered durable events."""

    ordered = tuple(events)
    if not ordered or ordered[0].type is not EventType.WORKFLOW_STARTED:
        raise TransitionError("journal must begin with workflow_started")
    task_ids = tuple(ordered[0].payload.get("task_ids", ()))
    snapshot = WorkflowSnapshot.new(workflow_id, task_ids)
    previous_time = 0
    for event in ordered:
        if event.logical_time != previous_time + 1:
            raise TransitionError("logical_time must be contiguous and monotonic from one")
        snapshot = apply_event(snapshot, event)
        previous_time = event.logical_time
    return snapshot


def replay_from_checkpoint(
    checkpoint: WorkflowSnapshot, events: Iterable[Event]
) -> WorkflowSnapshot:
    """Apply a contiguous journal suffix to a schema-validated checkpoint."""

    snapshot = checkpoint
    expected = checkpoint.logical_time + 1
    for event in events:
        if event.logical_time != expected:
            raise TransitionError("checkpoint cursor does not match suffix")
        snapshot = apply_event(snapshot, event)
        expected += 1
    return snapshot


__all__ = ["TransitionError", "WorkflowSnapshot", "apply_event", "replay", "replay_from_checkpoint"]
