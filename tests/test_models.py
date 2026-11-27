from __future__ import annotations

import json

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agentfabric.models import (
    Event,
    EventType,
    TaskDefinition,
    TaskKind,
    TaskState,
    TransitionError,
    WorkflowDefinition,
    WorkflowState,
)


def test_definition_rejects_duplicate_task_ids() -> None:
    with pytest.raises(ValueError, match="unique"):
        WorkflowDefinition(
            workflow_type="demo",
            version="v1",
            tasks=(
                TaskDefinition("same", TaskKind.MODEL, {}),
                TaskDefinition("same", TaskKind.MODEL, {}),
            ),
        )


def test_definition_rejects_malformed_input_and_resource_limits() -> None:
    with pytest.raises(ValueError, match="input"):
        TaskDefinition("bad", TaskKind.MODEL, [])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at most 128"):
        WorkflowDefinition(
            workflow_type="demo",
            version="v1",
            tasks=tuple(TaskDefinition(str(index), TaskKind.MODEL, {}) for index in range(129)),
        )


def test_event_json_is_canonical() -> None:
    event = Event(2, EventType.TASK_SUCCEEDED, "task", {"z": 1, "a": [2, 1]})

    assert event.to_json() == (
        '{"logical_time":2,"payload":{"a":[2,1],"z":1},'
        '"task_id":"task","type":"task_succeeded","version":1}'
    )
    assert json.loads(event.to_json())["logical_time"] == 2


@given(st.dictionaries(st.text(min_size=1, max_size=4), st.integers(), max_size=5))
def test_event_serialization_is_stable(payload: dict[str, int]) -> None:
    event = Event(1, EventType.WORKFLOW_STARTED, None, payload)

    assert event.to_json() == event.to_json()


def test_state_enums_include_terminal_and_uncertain_states() -> None:
    assert WorkflowState.NEEDS_RECONCILIATION.value == "needs_reconciliation"
    assert TaskState.UNCERTAIN.value == "uncertain"


def test_transition_error_is_domain_specific() -> None:
    assert issubclass(TransitionError, ValueError)
