from __future__ import annotations

from pathlib import Path

import pytest

from agentfabric.models import Event, EventType
from agentfabric.replay import WorkflowSnapshot, apply_event
from agentfabric.sqlite_journal import SQLiteJournal


def _started_snapshot() -> tuple[Event, WorkflowSnapshot]:
    event = Event(1, EventType.WORKFLOW_STARTED, None, {"task_ids": ["one"]})
    snapshot = apply_event(WorkflowSnapshot.new("wf-1", ("one",)), event)
    return event, snapshot


def test_append_and_checkpoint_survive_reopen(tmp_path: Path) -> None:
    database = tmp_path / "runtime.db"
    event, snapshot = _started_snapshot()

    with SQLiteJournal(database) as journal:
        journal.append("wf-1", event, snapshot)

    with SQLiteJournal(database) as journal:
        assert journal.events("wf-1") == (event,)
        assert journal.checkpoint("wf-1") == snapshot


def test_create_is_idempotent_and_does_not_duplicate_creation_event(tmp_path: Path) -> None:
    database = tmp_path / "runtime.db"
    event, snapshot = _started_snapshot()

    with SQLiteJournal(database) as journal:
        assert journal.create("request-1", "wf-1", event, snapshot) == "wf-1"
        assert journal.create("request-1", "different-id", event, snapshot) == "wf-1"
        assert journal.events("wf-1") == (event,)


def test_injected_failure_rolls_back_event_and_checkpoint(tmp_path: Path) -> None:
    database = tmp_path / "runtime.db"
    event, snapshot = _started_snapshot()

    def fail_before_commit(_: Event) -> None:
        raise RuntimeError("injected database failure")

    with SQLiteJournal(database, before_commit=fail_before_commit) as journal:
        with pytest.raises(RuntimeError, match="injected"):
            journal.append("wf-1", event, snapshot)
        assert journal.events("wf-1") == ()
        assert journal.checkpoint("wf-1") is None


def test_events_are_returned_in_logical_time_order(tmp_path: Path) -> None:
    database = tmp_path / "runtime.db"
    started, snapshot = _started_snapshot()
    task_started = Event(2, EventType.TASK_STARTED, "one", {"attempt": 1})

    with SQLiteJournal(database) as journal:
        journal.append("wf-1", started, snapshot)
        journal.append("wf-1", task_started, apply_event(snapshot, task_started))

        assert journal.events("wf-1") == (started, task_started)
