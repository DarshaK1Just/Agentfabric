from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agentfabric.fakes import FakeProvider, ProviderOutcome
from agentfabric.models import (
    Event,
    EventType,
    TaskDefinition,
    TaskKind,
    TaskState,
    WorkflowDefinition,
    WorkflowState,
)
from agentfabric.replay import TransitionError, apply_event, replay_from_checkpoint
from agentfabric.runtime import DefinitionConflict, Runtime
from agentfabric.sqlite_journal import IdempotencyConflict, SQLiteJournal


def _definition(
    *, external: bool = True, payload: str = "A", attempts: int = 2, version: str = "v1"
) -> WorkflowDefinition:
    task = TaskDefinition("work", TaskKind.TOOL, {"payload": payload}, attempts, external)
    return WorkflowDefinition("qa", version, (task,))


@pytest.mark.parametrize(
    "drift",
    (
        _definition(external=False),
        _definition(payload="B"),
        _definition(attempts=1),
        _definition(version="v2"),
    ),
)
def test_live_execution_rejects_definition_drift_before_provider_dispatch(
    tmp_path: Path, drift: WorkflowDefinition
) -> None:
    provider = FakeProvider({"work": (ProviderOutcome.succeeded({}),)})
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, provider)
        workflow_id = runtime.start(_definition(), "request")
        with pytest.raises(DefinitionConflict):
            runtime.run(workflow_id, drift)
        assert provider.calls == []
        assert [event.type for event in journal.events(workflow_id)] == [EventType.WORKFLOW_STARTED]


def test_idempotency_key_rejects_conflicting_durable_intent_after_reopen(tmp_path: Path) -> None:
    database = tmp_path / "runtime.db"
    with SQLiteJournal(database) as journal:
        workflow_id = Runtime(journal, FakeProvider({})).start(_definition(), "request")
    with SQLiteJournal(database) as journal:
        runtime = Runtime(journal, FakeProvider({}))
        assert runtime.start(_definition(), "request") == workflow_id
        with pytest.raises(IdempotencyConflict):
            runtime.start(_definition(payload="B"), "request")
        assert len(journal.events(workflow_id)) == 1


def test_recovery_before_external_intent_safely_resumes_from_pending(tmp_path: Path) -> None:
    provider = FakeProvider({"work": (ProviderOutcome.succeeded({"ok": True}),)})
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, provider)
        workflow_id = runtime.start(_definition(), "request")
        snapshot = journal.checkpoint(workflow_id)
        assert snapshot is not None
        started = Event(2, EventType.TASK_STARTED, "work", {"attempt": 1})
        journal.append(workflow_id, started, apply_event(snapshot, started))
        recovered = runtime.recover(workflow_id)
        finished = runtime.run(workflow_id, _definition())
        assert recovered.task_states == {"work": TaskState.PENDING}
        assert finished.workflow_state is WorkflowState.SUCCEEDED
        assert provider.calls == ["work"]


def test_recovery_retries_interrupted_nonexternal_task_within_attempt_budget(
    tmp_path: Path,
) -> None:
    definition = _definition(external=False, attempts=2)
    provider = FakeProvider({"work": (ProviderOutcome.succeeded({"ok": True}),)})
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, provider)
        workflow_id = runtime.start(definition, "request")
        snapshot = journal.checkpoint(workflow_id)
        assert snapshot is not None
        started = Event(2, EventType.TASK_STARTED, "work", {"attempt": 1})
        journal.append(workflow_id, started, apply_event(snapshot, started))

        assert runtime.recover(workflow_id).task_states == {"work": TaskState.PENDING}
        assert runtime.run(workflow_id).workflow_state is WorkflowState.SUCCEEDED
        assert provider.calls == ["work"]


def test_recovery_fails_interrupted_nonexternal_task_at_attempt_budget(tmp_path: Path) -> None:
    definition = _definition(external=False, attempts=1)
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, FakeProvider({}))
        workflow_id = runtime.start(definition, "request")
        snapshot = journal.checkpoint(workflow_id)
        assert snapshot is not None
        started = Event(2, EventType.TASK_STARTED, "work", {"attempt": 1})
        journal.append(workflow_id, started, apply_event(snapshot, started))

        recovered = runtime.recover(workflow_id)

        assert recovered.workflow_state is WorkflowState.FAILED
        assert recovered.task_states == {"work": TaskState.FAILED}


@pytest.mark.parametrize("terminal", (EventType.TASK_FAILED, EventType.TASK_TIMED_OUT))
def test_recovery_completes_workflow_after_durable_nonexternal_terminal_task(
    tmp_path: Path, terminal: EventType
) -> None:
    definition = _definition(external=False, attempts=2)
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, FakeProvider({}))
        workflow_id = runtime.start(definition, "request")
        snapshot = journal.checkpoint(workflow_id)
        assert snapshot is not None
        for event in (
            Event(2, EventType.TASK_STARTED, "work", {"attempt": 1}),
            Event(3, EventType.TASK_RETRY_SCHEDULED, "work", {"reason": "retry"}),
            Event(4, EventType.TASK_STARTED, "work", {"attempt": 2}),
            Event(5, terminal, "work", {"reason": "terminal"}),
        ):
            snapshot = apply_event(snapshot, event)
            journal.append(workflow_id, event, snapshot)

        assert runtime.recover(workflow_id).workflow_state is WorkflowState.FAILED
        assert runtime.recover(workflow_id).workflow_state is WorkflowState.FAILED
        assert runtime.run(workflow_id).workflow_state is WorkflowState.FAILED


def test_recovery_after_uncertain_persistence_promotes_once_without_provider(
    tmp_path: Path,
) -> None:
    provider = FakeProvider({})
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, provider)
        workflow_id = runtime.start(_definition(), "request")
        snapshot = journal.checkpoint(workflow_id)
        assert snapshot is not None
        for event in (
            Event(2, EventType.TASK_STARTED, "work", {"attempt": 1}),
            Event(3, EventType.EFFECT_INTENDED, "work", {}),
            Event(4, EventType.TASK_UNCERTAIN, "work", {"reason": "crash"}),
        ):
            snapshot = apply_event(snapshot, event)
            journal.append(workflow_id, event, snapshot)
        recovered = runtime.recover(workflow_id)
        assert recovered.workflow_state is WorkflowState.NEEDS_RECONCILIATION
        assert recovered.task_states == {"work": TaskState.UNCERTAIN}
        assert provider.calls == []


def test_cancel_after_external_intent_preserves_reconciliation(tmp_path: Path) -> None:
    provider = FakeProvider({})
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, provider)
        workflow_id = runtime.start(_definition(), "request")
        snapshot = journal.checkpoint(workflow_id)
        assert snapshot is not None
        for event in (
            Event(2, EventType.TASK_STARTED, "work", {"attempt": 1}),
            Event(3, EventType.EFFECT_INTENDED, "work", {}),
        ):
            snapshot = apply_event(snapshot, event)
            journal.append(workflow_id, event, snapshot)

        canceled = runtime.cancel(workflow_id)

        assert canceled.workflow_state is WorkflowState.NEEDS_RECONCILIATION
        assert canceled.task_states == {"work": TaskState.UNCERTAIN}
        assert runtime.cancel(workflow_id).workflow_state is WorkflowState.NEEDS_RECONCILIATION
        assert provider.calls == []


def test_checkpoint_plus_suffix_matches_full_replay_and_rejects_bad_cursor(
    tmp_path: Path,
) -> None:
    definition = WorkflowDefinition(
        "qa",
        "v1",
        (TaskDefinition("one", TaskKind.MODEL, {}), TaskDefinition("two", TaskKind.MODEL, {})),
    )
    provider = FakeProvider(
        {
            "one": (ProviderOutcome.succeeded({"one": 1}),),
            "two": (ProviderOutcome.succeeded({"two": 2}),),
        }
    )
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, provider)
        workflow_id = runtime.start(definition, "request")
        full = runtime.run(workflow_id, definition)
        checkpoint = journal.checkpoint_at(workflow_id, 2)
        events = journal.events(workflow_id)
        assert checkpoint is not None
        assert replay_from_checkpoint(checkpoint, events[2:]) == full
        with pytest.raises(TransitionError, match="checkpoint cursor"):
            replay_from_checkpoint(checkpoint, events[3:])


def test_historical_checkpoint_must_match_durable_event_prefix(tmp_path: Path) -> None:
    database = tmp_path / "runtime.db"
    definition = WorkflowDefinition(
        "qa",
        "v1",
        (TaskDefinition("work", TaskKind.MODEL, {}),),
    )
    with SQLiteJournal(database) as journal:
        runtime = Runtime(journal, FakeProvider({"work": (ProviderOutcome.succeeded({}),)}))
        workflow_id = runtime.start(definition, "request")
        runtime.run(workflow_id)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE checkpoint_history SET snapshot_json = ? "
            "WHERE workflow_id = ? AND logical_time = 2",
            (
                '{"attempts":{"work":9},"logical_time":2,"outputs":{},'
                '"task_states":{"work":"running"},"workflow_id":"'
                + workflow_id
                + '","workflow_state":"running"}',
                workflow_id,
            ),
        )
    with SQLiteJournal(database) as journal, pytest.raises(
        ValueError, match="does not match deterministic replay"
    ):
        journal.checkpoint_at(workflow_id, 2)


def test_checkpoint_cursor_mismatch_is_rejected(tmp_path: Path) -> None:
    database = tmp_path / "runtime.db"
    with SQLiteJournal(database) as journal:
        workflow_id = Runtime(journal, FakeProvider({})).start(_definition(), "request")
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE checkpoints SET logical_time = 99 WHERE workflow_id = ?",
            (workflow_id,),
        )
    with SQLiteJournal(database) as journal, pytest.raises(
        ValueError, match="checkpoint cursor"
    ):
        journal.checkpoint(workflow_id)


@pytest.mark.parametrize("table", ("checkpoints", "checkpoint_history"))
def test_unknown_checkpoint_schema_version_is_rejected(tmp_path: Path, table: str) -> None:
    database = tmp_path / "runtime.db"
    with SQLiteJournal(database) as journal:
        workflow_id = Runtime(journal, FakeProvider({})).start(_definition(), "request")
    with sqlite3.connect(database) as connection:
        if table == "checkpoints":
            connection.execute(
                "UPDATE checkpoints SET snapshot_json = json_set(snapshot_json, '$.version', 999) "
                "WHERE workflow_id = ?",
                (workflow_id,),
            )
        else:
            connection.execute(
                "UPDATE checkpoint_history SET snapshot_json = "
                "json_set(snapshot_json, '$.version', 999) "
                "WHERE workflow_id = ? AND logical_time = 1",
                (workflow_id,),
            )
    with SQLiteJournal(database) as journal, pytest.raises(ValueError, match="checkpoint version"):
        if table == "checkpoints":
            Runtime(journal, FakeProvider({})).recover(workflow_id)
        else:
            journal.checkpoint_at(workflow_id, 1)


def test_runtime_rejects_checkpoint_that_disagrees_with_event_replay(tmp_path: Path) -> None:
    database = tmp_path / "runtime.db"
    with SQLiteJournal(database) as journal:
        workflow_id = Runtime(journal, FakeProvider({})).start(_definition(), "request")
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE checkpoints SET snapshot_json = ? WHERE workflow_id = ?",
            (
                '{"attempts":{"work":7},"logical_time":1,"outputs":{},'
                '"task_states":{"work":"pending"},"workflow_id":"' + workflow_id + '"'
                ',"workflow_state":"running"}',
                workflow_id,
            ),
        )
    with SQLiteJournal(database) as journal, pytest.raises(
        ValueError, match="does not match deterministic replay"
    ):
        Runtime(journal, FakeProvider({})).recover(workflow_id)
