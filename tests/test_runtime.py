from __future__ import annotations

from pathlib import Path

from agentfabric.fakes import FakeProvider, ProviderOutcome
from agentfabric.models import (
    TaskDefinition,
    TaskKind,
    TaskState,
    WorkflowDefinition,
    WorkflowState,
)
from agentfabric.runtime import Runtime
from agentfabric.sqlite_journal import SQLiteJournal


def _definition(*, external: bool = False, attempts: int = 2) -> WorkflowDefinition:
    return WorkflowDefinition(
        workflow_type="demo",
        version="v1",
        tasks=(
            TaskDefinition(
                "work", TaskKind.TOOL if external else TaskKind.MODEL, {}, attempts, external
            ),
        ),
    )


def test_retry_is_bounded_and_records_only_final_output(tmp_path: Path) -> None:
    provider = FakeProvider(
        {"work": (ProviderOutcome.retryable("transient"), ProviderOutcome.succeeded({"value": 7}))}
    )
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, provider)
        workflow_id = runtime.start(_definition(), "request-1")

        snapshot = runtime.run(workflow_id, _definition())

        assert snapshot.workflow_state is WorkflowState.SUCCEEDED
        assert snapshot.task_states == {"work": TaskState.SUCCEEDED}
        assert snapshot.outputs == {"work": {"value": 7}}
        assert provider.calls == ["work", "work"]


def test_duplicate_request_returns_same_workflow_without_duplicate_event(tmp_path: Path) -> None:
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, FakeProvider({}))

        first = runtime.start(_definition(), "same-request")
        second = runtime.start(_definition(), "same-request")

        assert first == second
        assert len(journal.events(first)) == 1


def test_timeout_is_terminal_and_not_retried(tmp_path: Path) -> None:
    provider = FakeProvider({"work": (ProviderOutcome.timed_out("deadline"),)})
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, provider)
        workflow_id = runtime.start(_definition(), "request-1")

        snapshot = runtime.run(workflow_id, _definition())

        assert snapshot.workflow_state is WorkflowState.FAILED
        assert snapshot.task_states == {"work": TaskState.FAILED}
        assert provider.calls == ["work"]


def test_cancel_prevents_task_dispatch(tmp_path: Path) -> None:
    provider = FakeProvider({"work": (ProviderOutcome.succeeded({}),)})
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, provider)
        workflow_id = runtime.start(_definition(), "request-1")
        runtime.cancel(workflow_id)

        snapshot = runtime.run(workflow_id, _definition())

        assert snapshot.workflow_state is WorkflowState.CANCELED
        assert provider.calls == []


def test_replay_is_provider_free_and_matches_execution(tmp_path: Path) -> None:
    provider = FakeProvider({"work": (ProviderOutcome.succeeded({"answer": "fixed"}),)})
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, provider)
        workflow_id = runtime.start(_definition(), "request-1")
        executed = runtime.run(workflow_id, _definition())

        replayed = runtime.replay(workflow_id)

        assert replayed == executed
        assert provider.calls == ["work"]


def test_uncertain_external_effect_fails_closed_without_retry(tmp_path: Path) -> None:
    provider = FakeProvider({"work": (ProviderOutcome.uncertain("connection dropped"),)})
    with SQLiteJournal(tmp_path / "runtime.db") as journal:
        runtime = Runtime(journal, provider)
        workflow_id = runtime.start(_definition(external=True), "request-1")

        snapshot = runtime.run(workflow_id, _definition(external=True))

        assert snapshot.workflow_state is WorkflowState.NEEDS_RECONCILIATION
        assert snapshot.task_states == {"work": TaskState.UNCERTAIN}
        assert provider.calls == ["work"]
