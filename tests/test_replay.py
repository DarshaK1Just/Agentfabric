from __future__ import annotations

import pytest

from agentfabric.models import Event, EventType, TaskState, WorkflowState
from agentfabric.replay import TransitionError, WorkflowSnapshot, replay


def test_replay_reconstructs_success_from_recorded_output() -> None:
    events = (
        Event(1, EventType.WORKFLOW_STARTED, None, {"task_ids": ["summarize"]}),
        Event(2, EventType.TASK_STARTED, "summarize", {"attempt": 1}),
        Event(3, EventType.TASK_SUCCEEDED, "summarize", {"output": {"answer": "ok"}}),
        Event(4, EventType.WORKFLOW_SUCCEEDED, None, {}),
    )

    snapshot = replay("wf-1", events)

    assert snapshot.workflow_state is WorkflowState.SUCCEEDED
    assert snapshot.task_states == {"summarize": TaskState.SUCCEEDED}
    assert snapshot.outputs == {"summarize": {"answer": "ok"}}


def test_replay_rejects_success_before_task_started() -> None:
    events = (
        Event(1, EventType.WORKFLOW_STARTED, None, {"task_ids": ["summarize"]}),
        Event(2, EventType.TASK_SUCCEEDED, "summarize", {"output": {}}),
    )

    with pytest.raises(TransitionError, match="task_succeeded"):
        replay("wf-1", events)


def test_replay_rejects_non_monotonic_logical_time() -> None:
    events = (
        Event(2, EventType.WORKFLOW_STARTED, None, {"task_ids": []}),
        Event(1, EventType.WORKFLOW_SUCCEEDED, None, {}),
    )

    with pytest.raises(TransitionError, match="monotonic"):
        replay("wf-1", events)


def test_snapshot_starts_pending() -> None:
    snapshot = WorkflowSnapshot.new("wf-1", ("a",))

    assert snapshot.workflow_state is WorkflowState.PENDING
    assert snapshot.task_states == {"a": TaskState.PENDING}
