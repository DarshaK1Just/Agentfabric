"""Sequential deterministic runtime commands for the S01 MVP."""

from __future__ import annotations

import hashlib

from agentfabric.fakes import ProviderOutcome, ProviderStatus
from agentfabric.models import (
    Event,
    EventType,
    TaskDefinition,
    TaskState,
    WorkflowDefinition,
    WorkflowState,
)
from agentfabric.ports import Journal, Provider
from agentfabric.replay import WorkflowSnapshot, apply_event, replay


class Runtime:
    """Execute one ordered workflow without exposing a persistence implementation."""

    def __init__(self, journal: Journal, provider: Provider) -> None:
        self._journal = journal
        self._provider = provider

    @staticmethod
    def workflow_id_for(idempotency_key: str) -> str:
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:24]
        return f"wf-{digest}"

    def start(self, definition: WorkflowDefinition, idempotency_key: str) -> str:
        workflow_id = self.workflow_id_for(idempotency_key)
        snapshot = WorkflowSnapshot.new(
            workflow_id, tuple(task.task_id for task in definition.tasks)
        )
        event = Event(
            1,
            EventType.WORKFLOW_STARTED,
            None,
            {
                "task_ids": [task.task_id for task in definition.tasks],
                "definition": definition.to_payload(),
            },
        )
        started = apply_event(snapshot, event)
        fingerprint = hashlib.sha256(event.to_json().encode("utf-8")).hexdigest()
        return self._journal.create(idempotency_key, workflow_id, event, started, fingerprint)

    def definition(self, workflow_id: str) -> WorkflowDefinition:
        events = self._journal.events(workflow_id)
        if not events or events[0].type is not EventType.WORKFLOW_STARTED:
            raise ValueError("workflow has no durable start event")
        payload = events[0].payload.get("definition")
        if not isinstance(payload, dict):
            raise ValueError("workflow start event has no valid definition")
        return WorkflowDefinition.from_payload(payload)

    def run(
        self, workflow_id: str, definition: WorkflowDefinition | None = None
    ) -> WorkflowSnapshot:
        canonical = self.definition(workflow_id)
        if definition is not None and definition != canonical:
            raise DefinitionConflict("caller definition conflicts with durable definition")
        snapshot = self._load(workflow_id)
        if snapshot.workflow_state is not WorkflowState.RUNNING:
            return snapshot
        for task in canonical.tasks:
            if snapshot.workflow_state is not WorkflowState.RUNNING:
                break
            if snapshot.task_states[task.task_id] is not TaskState.PENDING:
                continue
            snapshot = self._run_task(workflow_id, snapshot, task)
        if snapshot.workflow_state is WorkflowState.RUNNING and all(
            state is TaskState.SUCCEEDED for state in snapshot.task_states.values()
        ):
            snapshot = self._emit(workflow_id, snapshot, EventType.WORKFLOW_SUCCEEDED, None, {})
        return snapshot

    def cancel(self, workflow_id: str) -> WorkflowSnapshot:
        snapshot = self._load(workflow_id)
        if snapshot.workflow_state is WorkflowState.RUNNING:
            snapshot = self.recover(workflow_id)
            if snapshot.workflow_state is not WorkflowState.RUNNING:
                return snapshot
            return self._emit(workflow_id, snapshot, EventType.WORKFLOW_CANCELED, None, {})
        return snapshot

    def replay(self, workflow_id: str) -> WorkflowSnapshot:
        return replay(workflow_id, self._journal.events(workflow_id))

    def recover(self, workflow_id: str) -> WorkflowSnapshot:
        """Fail closed when a durable external intent has no durable completion."""

        snapshot = self._load(workflow_id)
        definition = self.definition(workflow_id)
        events = self._journal.events(workflow_id)
        intended = {event.task_id for event in events if event.type is EventType.EFFECT_INTENDED}
        if snapshot.workflow_state is WorkflowState.RUNNING:
            if any(state is TaskState.FAILED for state in snapshot.task_states.values()):
                return self._emit(workflow_id, snapshot, EventType.WORKFLOW_FAILED, None, {})
            for task in definition.tasks:
                state = snapshot.task_states[task.task_id]
                if state is not TaskState.RUNNING and not (
                    task.external and state is TaskState.UNCERTAIN
                ):
                    continue
                if not task.external:
                    if snapshot.attempts[task.task_id] < task.max_attempts:
                        snapshot = self._emit(
                            workflow_id,
                            snapshot,
                            EventType.TASK_RETRY_SCHEDULED,
                            task.task_id,
                            {"reason": "recovered interrupted nonexternal task"},
                        )
                        continue
                    return self._fail_task(
                        workflow_id,
                        snapshot,
                        task.task_id,
                        "recovered nonexternal task exceeded attempt budget",
                    )
                if state is TaskState.UNCERTAIN or task.task_id in intended:
                    if state is TaskState.RUNNING:
                        snapshot = self._emit(
                            workflow_id,
                            snapshot,
                            EventType.TASK_UNCERTAIN,
                            task.task_id,
                            {"reason": "recovered ambiguous external effect"},
                        )
                    return self._emit(
                        workflow_id, snapshot, EventType.WORKFLOW_NEEDS_RECONCILIATION, None, {}
                    )
                snapshot = self._emit(
                    workflow_id,
                    snapshot,
                    EventType.TASK_RETRY_SCHEDULED,
                    task.task_id,
                    {"reason": "recovered before external intent"},
                )
        return snapshot

    def _run_task(
        self, workflow_id: str, snapshot: WorkflowSnapshot, task: TaskDefinition
    ) -> WorkflowSnapshot:
        while snapshot.workflow_state is WorkflowState.RUNNING:
            attempt = snapshot.attempts[task.task_id] + 1
            snapshot = self._emit(
                workflow_id, snapshot, EventType.TASK_STARTED, task.task_id, {"attempt": attempt}
            )
            if task.external:
                snapshot = self._emit(
                    workflow_id, snapshot, EventType.EFFECT_INTENDED, task.task_id, {}
                )
            outcome = self._call_provider(task)
            if outcome.status is ProviderStatus.SUCCEEDED:
                if task.external:
                    snapshot = self._emit(
                        workflow_id, snapshot, EventType.EFFECT_COMPLETED, task.task_id, {}
                    )
                return self._emit(
                    workflow_id,
                    snapshot,
                    EventType.TASK_SUCCEEDED,
                    task.task_id,
                    {"output": dict(outcome.output or {})},
                )
            if outcome.status is ProviderStatus.RETRYABLE_FAILURE and not task.external:
                if attempt < task.max_attempts:
                    snapshot = self._emit(
                        workflow_id,
                        snapshot,
                        EventType.TASK_RETRY_SCHEDULED,
                        task.task_id,
                        {"reason": outcome.detail},
                    )
                    continue
                return self._fail_task(workflow_id, snapshot, task.task_id, outcome.detail)
            if outcome.status is ProviderStatus.UNCERTAIN or task.external:
                snapshot = self._emit(
                    workflow_id,
                    snapshot,
                    EventType.TASK_UNCERTAIN,
                    task.task_id,
                    {"reason": outcome.detail},
                )
                return self._emit(
                    workflow_id, snapshot, EventType.WORKFLOW_NEEDS_RECONCILIATION, None, {}
                )
            if outcome.status is ProviderStatus.TIMED_OUT:
                snapshot = self._emit(
                    workflow_id,
                    snapshot,
                    EventType.TASK_TIMED_OUT,
                    task.task_id,
                    {"reason": outcome.detail},
                )
                return self._emit(workflow_id, snapshot, EventType.WORKFLOW_FAILED, None, {})
            return self._fail_task(workflow_id, snapshot, task.task_id, outcome.detail)
        return snapshot

    def _fail_task(
        self, workflow_id: str, snapshot: WorkflowSnapshot, task_id: str, reason: str
    ) -> WorkflowSnapshot:
        snapshot = self._emit(
            workflow_id, snapshot, EventType.TASK_FAILED, task_id, {"reason": reason}
        )
        return self._emit(workflow_id, snapshot, EventType.WORKFLOW_FAILED, None, {})

    def _call_provider(self, task: TaskDefinition) -> ProviderOutcome:
        return self._provider.run(task)

    def _load(self, workflow_id: str) -> WorkflowSnapshot:
        checkpoint = self._journal.checkpoint(workflow_id)
        rebuilt = self.replay(workflow_id)
        if checkpoint is not None and checkpoint != rebuilt:
            raise ValueError("checkpoint does not match deterministic replay")
        return checkpoint or rebuilt

    def _emit(
        self,
        workflow_id: str,
        snapshot: WorkflowSnapshot,
        event_type: EventType,
        task_id: str | None,
        payload: dict[str, object],
    ) -> WorkflowSnapshot:
        logical_time = self._journal.next_logical_time(workflow_id)
        event = Event(logical_time, event_type, task_id, payload)
        updated = apply_event(snapshot, event)
        self._journal.append(workflow_id, event, updated)
        return updated


class DefinitionConflict(ValueError):
    """The live caller attempted to override a durable workflow definition."""
