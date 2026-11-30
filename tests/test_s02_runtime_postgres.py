from __future__ import annotations

import os
import time

import pytest

from agentfabric.fakes import FakeProvider, ProviderOutcome
from agentfabric.models import (
    Event,
    EventType,
    TaskDefinition,
    TaskKind,
    WorkflowDefinition,
    WorkflowState,
)
from agentfabric.postgres_runtime import PostgresRuntimeStore
from agentfabric.replay import apply_event, replay_from_checkpoint
from agentfabric.runtime import Runtime

requires_postgres = pytest.mark.skipif(
    "AGENTFABRIC_S02_DSN" not in os.environ,
    reason="requires reviewer-owned disposable S02 PostgreSQL",
)


def _definition(*, external: bool = False) -> WorkflowDefinition:
    return WorkflowDefinition(
        workflow_type="postgres-demo",
        version="v1",
        tasks=(
            TaskDefinition(
                "work",
                TaskKind.TOOL if external else TaskKind.MODEL,
                {"value": 1},
                external=external,
            ),
        ),
    )


@requires_postgres
def test_fenced_postgres_worker_runs_typed_runtime_and_acks_terminal_workflow() -> None:
    store = PostgresRuntimeStore(os.environ["AGENTFABRIC_S02_DSN"])
    store.reset_for_test()
    definition = _definition()
    workflow_id = Runtime(store, FakeProvider({})).start(definition, "request")
    claim = store.claim_next("worker-a", 10)
    assert claim == (workflow_id, 1)
    provider = FakeProvider({"work": (ProviderOutcome.succeeded({"answer": 7}),)})

    executed = Runtime(store.worker_journal(*claim), provider).run(workflow_id)
    store.ack(*claim)

    assert executed.workflow_state is WorkflowState.SUCCEEDED
    assert provider.calls == ["work"]
    assert store.checkpoint_at(workflow_id, executed.logical_time) == executed
    assert store.reclaim_expired() == 0


@requires_postgres
def test_expired_claim_is_reclaimed_and_new_fence_executes_once() -> None:
    store = PostgresRuntimeStore(os.environ["AGENTFABRIC_S02_DSN"])
    store.reset_for_test()
    workflow_id = Runtime(store, FakeProvider({})).start(_definition(), "request")
    first = store.claim_next("worker-a", 1)
    assert first == (workflow_id, 1)

    time.sleep(1.1)
    assert store.reclaim_expired() == 1
    second = store.claim_next("worker-b", 10)
    assert second == (workflow_id, 2)
    provider = FakeProvider({"work": (ProviderOutcome.succeeded({}),)})
    Runtime(store.worker_journal(*second), provider).run(workflow_id)
    store.ack(*second)

    assert provider.calls == ["work"]


@requires_postgres
def test_reclaimed_external_intent_never_authorizes_a_second_provider_dispatch() -> None:
    store = PostgresRuntimeStore(os.environ["AGENTFABRIC_S02_DSN"])
    store.reset_for_test()
    definition = _definition(external=True)
    workflow_id = Runtime(store, FakeProvider({})).start(definition, "request")
    first = store.claim_next("worker-a", 1)
    assert first == (workflow_id, 1)
    worker = store.worker_journal(*first)
    snapshot = worker.checkpoint(workflow_id)
    assert snapshot is not None
    for event in (
        Event(2, EventType.TASK_STARTED, "work", {"attempt": 1}),
        Event(3, EventType.EFFECT_INTENDED, "work", {}),
    ):
        snapshot = apply_event(snapshot, event)
        worker.append(workflow_id, event, snapshot)

    time.sleep(1.1)
    assert store.reclaim_expired() == 1
    second = store.claim_next("worker-b", 10)
    assert second == (workflow_id, 2)
    provider = FakeProvider({"work": (ProviderOutcome.succeeded({}),)})
    recovered = Runtime(store.worker_journal(*second), provider).recover(workflow_id)
    store.ack(*second)

    assert recovered.workflow_state is WorkflowState.NEEDS_RECONCILIATION
    assert provider.calls == []


@requires_postgres
def test_checkpoint_plus_suffix_equals_typed_full_replay() -> None:
    store = PostgresRuntimeStore(os.environ["AGENTFABRIC_S02_DSN"])
    store.reset_for_test()
    workflow_id = Runtime(store, FakeProvider({})).start(_definition(), "request")
    claim = store.claim_next("worker-a", 10)
    assert claim == (workflow_id, 1)
    executed = Runtime(
        store.worker_journal(*claim),
        FakeProvider({"work": (ProviderOutcome.succeeded({"answer": 7}),)}),
    ).run(workflow_id)

    start_checkpoint = store.checkpoint_at(workflow_id, 1)
    assert start_checkpoint is not None
    suffix = tuple(event for event in store.events(workflow_id) if event.logical_time > 1)
    assert replay_from_checkpoint(start_checkpoint, suffix) == executed


@requires_postgres
def test_failure_after_event_insert_rolls_back_typed_checkpoint_and_history() -> None:
    def fail_after_event(_: Event) -> None:
        raise RuntimeError("injected checkpoint failure")

    store = PostgresRuntimeStore(os.environ["AGENTFABRIC_S02_DSN"])
    store.reset_for_test()
    workflow_id = Runtime(store, FakeProvider({})).start(_definition(), "request")
    claim = store.claim_next("worker-a", 10)
    assert claim == (workflow_id, 1)
    failing_store = PostgresRuntimeStore(
        os.environ["AGENTFABRIC_S02_DSN"],
        before_checkpoint=fail_after_event,
    )
    worker = failing_store.worker_journal(*claim)
    initial = worker.checkpoint(workflow_id)
    assert initial is not None
    started = Event(2, EventType.TASK_STARTED, "work", {"attempt": 1})

    with pytest.raises(RuntimeError, match="injected"):
        worker.append(workflow_id, started, apply_event(initial, started))

    assert tuple(event.logical_time for event in store.events(workflow_id)) == (1,)
    assert store.checkpoint(workflow_id) == initial
    assert store.checkpoint_at(workflow_id, 2) is None
