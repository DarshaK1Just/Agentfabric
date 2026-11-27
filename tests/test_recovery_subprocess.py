from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from agentfabric.fakes import FakeProvider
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
