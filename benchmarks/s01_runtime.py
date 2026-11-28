"""Synthetic, offline S01 runtime benchmark; not production-load evidence."""

from __future__ import annotations

import argparse
import json
import os
import platform
import resource
import subprocess
import time
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path

from agentfabric.fakes import FakeProvider, ProviderOutcome
from agentfabric.models import Event, EventType, TaskDefinition, TaskKind, WorkflowDefinition
from agentfabric.replay import WorkflowSnapshot, apply_event
from agentfabric.runtime import Runtime
from agentfabric.sqlite_journal import SQLiteJournal


def _definition() -> WorkflowDefinition:
    return WorkflowDefinition(
        "benchmark", "v1", (TaskDefinition("work", TaskKind.MODEL, {"payload": "x"}),)
    )


def _percentiles(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)

    def at(percentile: float) -> float:
        index = min(len(ordered) - 1, int((len(ordered) - 1) * percentile))
        return round(ordered[index], 6)

    return {"p50": at(0.5), "p95": at(0.95), "p99": at(0.99)}


def _elapsed_ms(operation: Callable[[], object]) -> float:
    started = time.perf_counter_ns()
    operation()
    return (time.perf_counter_ns() - started) / 1_000_000


def _commit_sha() -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


def _runtime(journal: SQLiteJournal, index: int) -> Runtime:
    provider = FakeProvider({"work": (ProviderOutcome.succeeded({"n": index}),)})
    return Runtime(journal, provider)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(".agentfabric-benchmark.db"))
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--warmup", type=int, default=10)
    args = parser.parse_args()
    if args.samples < 1 or args.warmup < 0:
        raise SystemExit("samples must be positive and warmup must be non-negative")
    args.db.unlink(missing_ok=True)
    event_database = args.db.with_name(f"{args.db.stem}-events{args.db.suffix}")
    event_database.unlink(missing_ok=True)
    definition = _definition()
    execution: list[float] = []
    replay: list[float] = []
    recovery: list[float] = []
    sequence_query: list[float] = []
    with SQLiteJournal(args.db) as journal:
        for index in range(args.warmup):
            runtime = _runtime(journal, index)
            runtime.run(runtime.start(definition, f"warmup-{index}"), definition)
        started = time.perf_counter_ns()
        for index in range(args.samples):
            runtime = _runtime(journal, index)
            workflow_id = runtime.start(definition, f"sample-{index}")
            execution.append(_elapsed_ms(_execute(runtime, workflow_id, definition)))
            replay.append(_elapsed_ms(_replay(runtime, workflow_id)))
            recovery.append(_elapsed_ms(_recover(runtime, workflow_id)))
            sequence_query.append(_elapsed_ms(_next_sequence(journal, workflow_id)))
        total_seconds = (time.perf_counter_ns() - started) / 1_000_000_000
        event_count = sum(
            len(journal.events(Runtime.workflow_id_for(f"sample-{index}")))
            for index in range(args.samples)
        )
    event_started = time.perf_counter_ns()
    with SQLiteJournal(event_database) as journal:
        for index in range(args.samples):
            workflow_id = f"event-{index}"
            snapshot = WorkflowSnapshot.new(workflow_id, ())
            event = Event(1, EventType.WORKFLOW_STARTED, None, {"task_ids": []})
            journal.append(workflow_id, event, apply_event(snapshot, event))
    event_seconds = (time.perf_counter_ns() - event_started) / 1_000_000_000
    measurement = {
        "benchmark": "agentfabric-s01-synthetic-sequential",
        "commit_sha": _commit_sha(),
        "database_bytes": {
            "runtime": args.db.stat().st_size,
            "events": event_database.stat().st_size,
        },
        "dependency_versions": {
            "agentfabric": version("agentfabric"),
            "python": platform.python_version(),
        },
        "hardware": {"cpu_count": os.cpu_count(), "platform": platform.platform()},
        "latency_ms": {
            "execution": _percentiles(execution),
            "recovery": _percentiles(recovery),
            "replay": _percentiles(replay),
            "next_logical_time_query": _percentiles(sequence_query),
        },
        "max_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        "throughput": {
            "event_persistence_per_second": round(args.samples / event_seconds, 3),
            "journal_events_in_workload_per_second": round(event_count / total_seconds, 3),
            "workflow_per_second": round(args.samples / total_seconds, 3),
        },
        "workload": {
            "events_per_workflow": 4,
            "provider": "deterministic fake",
            "samples": args.samples,
            "warmup": args.warmup,
        },
    }
    print(json.dumps(measurement, sort_keys=True))


def _execute(
    runtime: Runtime, workflow_id: str, definition: WorkflowDefinition
) -> Callable[[], object]:
    def operation() -> object:
        return runtime.run(workflow_id, definition)

    return operation


def _replay(runtime: Runtime, workflow_id: str) -> Callable[[], object]:
    def operation() -> object:
        return runtime.replay(workflow_id)

    return operation


def _recover(runtime: Runtime, workflow_id: str) -> Callable[[], object]:
    def operation() -> object:
        return runtime.recover(workflow_id)

    return operation


def _next_sequence(journal: SQLiteJournal, workflow_id: str) -> Callable[[], object]:
    def operation() -> object:
        return journal.next_logical_time(workflow_id)

    return operation


if __name__ == "__main__":
    main()
