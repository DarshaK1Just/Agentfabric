from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from agentfabric.fakes import FakeProvider, ProviderOutcome
from agentfabric.models import WorkflowState
from agentfabric.runtime import Runtime
from agentfabric.sqlite_journal import SQLiteJournal


def test_restart_after_effect_intent_never_reissues_external_action(tmp_path: Path) -> None:
    database = tmp_path / "crash.db"
    script = """
import os
import sys
from pathlib import Path
from agentfabric.fakes import FakeProvider, ProviderOutcome
from agentfabric.models import EventType, TaskDefinition, TaskKind, WorkflowDefinition
from agentfabric.runtime import Runtime
from agentfabric.sqlite_journal import SQLiteJournal

definition = WorkflowDefinition("demo", "v1", (TaskDefinition("pay", TaskKind.TOOL, {}, 1, True),))
def crash(event):
    if event.type is EventType.EFFECT_INTENDED:
        os._exit(17)
with SQLiteJournal(Path(sys.argv[1]), after_commit=crash) as journal:
    provider = FakeProvider({"pay": (ProviderOutcome.succeeded({"receipt": "r1"}),)})
    runtime = Runtime(journal, provider)
    workflow_id = runtime.start(definition, "request-1")
    runtime.run(workflow_id, definition)
"""
    result = subprocess.run([sys.executable, "-c", script, str(database)], check=False)

    assert result.returncode == 17
    provider = FakeProvider({})
    with SQLiteJournal(database) as journal:
        runtime = Runtime(journal, provider)
        snapshot = runtime.recover(Runtime.workflow_id_for("request-1"))

        assert snapshot.workflow_state is WorkflowState.NEEDS_RECONCILIATION
        assert provider.calls == []


def test_restart_after_task_started_before_intent_can_safely_resume(tmp_path: Path) -> None:
    database = tmp_path / "crash-before-intent.db"
    script = """
import os
import sys
from pathlib import Path
from agentfabric.fakes import FakeProvider, ProviderOutcome
from agentfabric.models import EventType, TaskDefinition, TaskKind, WorkflowDefinition
from agentfabric.runtime import Runtime
from agentfabric.sqlite_journal import SQLiteJournal

definition = WorkflowDefinition("demo", "v1", (TaskDefinition("pay", TaskKind.TOOL, {}, 1, True),))
def crash(event):
    if event.type is EventType.TASK_STARTED:
        os._exit(18)
with SQLiteJournal(Path(sys.argv[1]), after_commit=crash) as journal:
    runtime = Runtime(journal, FakeProvider({"pay": (ProviderOutcome.succeeded({}),)}))
    workflow_id = runtime.start(definition, "request-2")
    runtime.run(workflow_id, definition)
"""
    result = subprocess.run([sys.executable, "-c", script, str(database)], check=False)

    assert result.returncode == 18
    provider = FakeProvider({"pay": (ProviderOutcome.succeeded({}),)})
    with SQLiteJournal(database) as journal:
        runtime = Runtime(journal, provider)
        workflow_id = Runtime.workflow_id_for("request-2")
        assert runtime.recover(workflow_id).workflow_state is WorkflowState.RUNNING
        assert runtime.run(workflow_id).workflow_state is WorkflowState.SUCCEEDED
        assert provider.calls == ["pay"]


def test_restart_after_provider_return_before_final_result_needs_reconciliation(
    tmp_path: Path,
) -> None:
    database = tmp_path / "crash-after-provider.db"
    script = """
import os
import sys
from pathlib import Path
from agentfabric.fakes import FakeProvider, ProviderOutcome
from agentfabric.models import EventType, TaskDefinition, TaskKind, WorkflowDefinition
from agentfabric.runtime import Runtime
from agentfabric.sqlite_journal import SQLiteJournal

definition = WorkflowDefinition("demo", "v1", (TaskDefinition("pay", TaskKind.TOOL, {}, 1, True),))
def crash(event):
    if event.type is EventType.EFFECT_COMPLETED:
        os._exit(19)
with SQLiteJournal(Path(sys.argv[1]), after_commit=crash) as journal:
    runtime = Runtime(journal, FakeProvider({"pay": (ProviderOutcome.succeeded({}),)}))
    workflow_id = runtime.start(definition, "request-3")
    runtime.run(workflow_id, definition)
"""
    result = subprocess.run([sys.executable, "-c", script, str(database)], check=False)

    assert result.returncode == 19
    provider = FakeProvider({})
    with SQLiteJournal(database) as journal:
        snapshot = Runtime(journal, provider).recover(Runtime.workflow_id_for("request-3"))
        assert snapshot.workflow_state is WorkflowState.NEEDS_RECONCILIATION
        assert provider.calls == []


def test_restart_after_uncertain_persistence_finishes_reconciliation_once(tmp_path: Path) -> None:
    database = tmp_path / "crash-after-uncertain.db"
    script = """
import os
import sys
from pathlib import Path
from agentfabric.fakes import FakeProvider, ProviderOutcome
from agentfabric.models import EventType, TaskDefinition, TaskKind, WorkflowDefinition
from agentfabric.runtime import Runtime
from agentfabric.sqlite_journal import SQLiteJournal

definition = WorkflowDefinition("demo", "v1", (TaskDefinition("pay", TaskKind.TOOL, {}, 1, True),))
def crash(event):
    if event.type is EventType.TASK_UNCERTAIN:
        os._exit(20)
with SQLiteJournal(Path(sys.argv[1]), after_commit=crash) as journal:
    runtime = Runtime(journal, FakeProvider({"pay": (ProviderOutcome.uncertain("lost reply"),)}))
    workflow_id = runtime.start(definition, "request-4")
    runtime.run(workflow_id, definition)
"""
    result = subprocess.run([sys.executable, "-c", script, str(database)], check=False)

    assert result.returncode == 20
    provider = FakeProvider({})
    with SQLiteJournal(database) as journal:
        runtime = Runtime(journal, provider)
        workflow_id = Runtime.workflow_id_for("request-4")
        assert runtime.recover(workflow_id).workflow_state is WorkflowState.NEEDS_RECONCILIATION
        assert runtime.recover(workflow_id).workflow_state is WorkflowState.NEEDS_RECONCILIATION
        assert provider.calls == []


def test_restart_after_task_result_finishes_workflow_without_redispatch(tmp_path: Path) -> None:
    database = tmp_path / "crash-before-workflow-result.db"
    script = """
import os
import sys
from pathlib import Path
from agentfabric.fakes import FakeProvider, ProviderOutcome
from agentfabric.models import EventType, TaskDefinition, TaskKind, WorkflowDefinition
from agentfabric.runtime import Runtime
from agentfabric.sqlite_journal import SQLiteJournal

definition = WorkflowDefinition(
    "demo", "v1", (TaskDefinition("local", TaskKind.MODEL, {}, 1, False),)
)
def crash(event):
    if event.type is EventType.TASK_SUCCEEDED:
        os._exit(21)
with SQLiteJournal(Path(sys.argv[1]), after_commit=crash) as journal:
    runtime = Runtime(journal, FakeProvider({"local": (ProviderOutcome.succeeded({}),)}))
    workflow_id = runtime.start(definition, "request-5")
    runtime.run(workflow_id, definition)
"""
    result = subprocess.run([sys.executable, "-c", script, str(database)], check=False)

    assert result.returncode == 21
    provider = FakeProvider({})
    with SQLiteJournal(database) as journal:
        snapshot = Runtime(journal, provider).run(Runtime.workflow_id_for("request-5"))
        assert snapshot.workflow_state is WorkflowState.SUCCEEDED
        assert provider.calls == []
