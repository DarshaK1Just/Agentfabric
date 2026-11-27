"""One-command local demonstration of deterministic crash recovery and replay."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from agentfabric.fakes import FakeProvider, ProviderOutcome
from agentfabric.models import Event, EventType, TaskDefinition, TaskKind, WorkflowDefinition
from agentfabric.runtime import Runtime
from agentfabric.sqlite_journal import SQLiteJournal


def _definition() -> WorkflowDefinition:
    return WorkflowDefinition(
        workflow_type="crash-recovery-demo",
        version="v1",
        tasks=(
            TaskDefinition("prepare", TaskKind.MODEL, {"input": "synthetic"}),
            TaskDefinition("finalize", TaskKind.MODEL, {"input": "synthetic"}),
        ),
    )


def _crash_after_prepare(database: Path) -> None:
    def after_commit(event: Event) -> None:
        if event.type is EventType.TASK_SUCCEEDED and event.task_id == "prepare":
            os._exit(17)

    definition = _definition()
    with SQLiteJournal(database, after_commit=after_commit) as journal:
        runtime = Runtime(
            journal,
            FakeProvider(
                {
                    "prepare": (ProviderOutcome.succeeded({"prepared": True}),),
                    "finalize": (ProviderOutcome.succeeded({"result": "complete"}),),
                }
            ),
        )
        runtime.run(runtime.start(definition, "demo-request"), definition)


def _recover_and_validate(database: Path) -> None:
    workflow_id = Runtime.workflow_id_for("demo-request")
    provider = FakeProvider({"finalize": (ProviderOutcome.succeeded({"result": "complete"}),)})
    with SQLiteJournal(database) as journal:
        runtime = Runtime(journal, provider)
        definition = runtime.definition(workflow_id)
        recovered = runtime.recover(workflow_id)
        finished = runtime.run(workflow_id, definition)
        replayed = runtime.replay(workflow_id)
    print(f"recovered_state={recovered.workflow_state.value}")
    print(f"executed_provider_calls={','.join(provider.calls)}")
    print(f"replay_state={replayed.workflow_state.value}")
    valid = finished == replayed and replayed.outputs["finalize"] == {"result": "complete"}
    print(f"validated_result={'success' if valid else 'failure'}")
    if not valid:
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(".agentfabric-demo.db"))
    parser.add_argument("--phase", choices=("all", "crash", "recover"), default="all")
    args = parser.parse_args()
    if args.phase == "crash":
        _crash_after_prepare(args.db)
        return
    if args.phase == "recover":
        _recover_and_validate(args.db)
        return
    args.db.unlink(missing_ok=True)
    child = subprocess.run(
        [sys.executable, "-m", "agentfabric.demo", "--db", str(args.db), "--phase", "crash"],
        check=False,
    )
    print(f"interruption_exit={child.returncode}")
    if child.returncode != 17:
        raise SystemExit(child.returncode)
    _recover_and_validate(args.db)


if __name__ == "__main__":
    main()
