"""Fenced PostgreSQL implementation of the typed runtime journal contract.

The store owns admission and leases. A worker receives a journal bound to one
workflow and fence; the normal runtime cannot append without that authority.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable

import psycopg

from agentfabric.models import Event, WorkflowState
from agentfabric.replay import WorkflowSnapshot, replay
from agentfabric.sqlite_journal import IdempotencyConflict


class PostgresRuntimeStore:
    """PostgreSQL admission, recovery, and fenced typed-journal storage."""

    def __init__(
        self, dsn: str, *, before_checkpoint: Callable[[Event], None] | None = None
    ) -> None:
        self._connection = psycopg.connect(dsn, autocommit=True)
        self._before_checkpoint = before_checkpoint
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_runtime_events (
            workflow_id TEXT NOT NULL, logical_time BIGINT NOT NULL, event_json TEXT NOT NULL,
            PRIMARY KEY(workflow_id, logical_time))"""
        )
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_runtime_checkpoints (
            workflow_id TEXT PRIMARY KEY, snapshot_json TEXT NOT NULL,
            logical_time BIGINT NOT NULL)"""
        )
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_runtime_checkpoint_history (
            workflow_id TEXT NOT NULL, logical_time BIGINT NOT NULL, snapshot_json TEXT NOT NULL,
            PRIMARY KEY(workflow_id, logical_time))"""
        )
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_runtime_idempotency (
            idempotency_key TEXT PRIMARY KEY, workflow_id TEXT NOT NULL UNIQUE,
            fingerprint TEXT NOT NULL)"""
        )
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_runtime_queue (
            workflow_id TEXT PRIMARY KEY,
            available_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp())"""
        )
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_runtime_leases (
            workflow_id TEXT PRIMARY KEY, owner TEXT NOT NULL, fence BIGINT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL, acknowledged BOOLEAN NOT NULL DEFAULT FALSE)"""
        )

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> PostgresRuntimeStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def reset_for_test(self) -> None:
        self._connection.execute(
            """TRUNCATE agentfabric_s02_runtime_events, agentfabric_s02_runtime_checkpoints,
            agentfabric_s02_runtime_checkpoint_history, agentfabric_s02_runtime_idempotency,
            agentfabric_s02_runtime_queue, agentfabric_s02_runtime_leases"""
        )

    def create(
        self,
        idempotency_key: str,
        workflow_id: str,
        event: Event,
        checkpoint: WorkflowSnapshot,
        fingerprint: str | None = None,
    ) -> str:
        intent = fingerprint or _fingerprint(event)
        with self._connection.transaction():
            existing = self._connection.execute(
                """SELECT workflow_id, fingerprint FROM agentfabric_s02_runtime_idempotency
                WHERE idempotency_key = %s FOR UPDATE""",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if str(existing[1]) != intent:
                    raise IdempotencyConflict("idempotency key conflicts with durable intent")
                return str(existing[0])
            self._connection.execute(
                """INSERT INTO agentfabric_s02_runtime_idempotency
                VALUES (%s, %s, %s)""",
                (idempotency_key, workflow_id, intent),
            )
            self._insert(workflow_id, event, checkpoint)
            self._connection.execute(
                "INSERT INTO agentfabric_s02_runtime_queue(workflow_id) VALUES (%s)",
                (workflow_id,),
            )
        return workflow_id

    def append(self, workflow_id: str, event: Event, checkpoint: WorkflowSnapshot) -> None:
        raise UnfencedAppendError("PostgreSQL runtime append requires a leased worker journal")

    def events(self, workflow_id: str) -> tuple[Event, ...]:
        rows = self._connection.execute(
            """SELECT event_json FROM agentfabric_s02_runtime_events
            WHERE workflow_id = %s ORDER BY logical_time""",
            (workflow_id,),
        ).fetchall()
        return tuple(Event.from_json(str(row[0])) for row in rows)

    def checkpoint(self, workflow_id: str) -> WorkflowSnapshot | None:
        row = self._connection.execute(
            """SELECT snapshot_json, logical_time FROM agentfabric_s02_runtime_checkpoints
            WHERE workflow_id = %s""",
            (workflow_id,),
        ).fetchone()
        return self._decode_checkpoint(row)

    def checkpoint_at(self, workflow_id: str, logical_time: int) -> WorkflowSnapshot | None:
        row = self._connection.execute(
            """SELECT snapshot_json, logical_time
            FROM agentfabric_s02_runtime_checkpoint_history
            WHERE workflow_id = %s AND logical_time = %s""",
            (workflow_id, logical_time),
        ).fetchone()
        checkpoint = self._decode_checkpoint(row)
        if checkpoint is None:
            return None
        prefix = tuple(
            event for event in self.events(workflow_id) if event.logical_time <= logical_time
        )
        if checkpoint != replay(workflow_id, prefix):
            raise ValueError("checkpoint does not match deterministic replay")
        return checkpoint

    def next_logical_time(self, workflow_id: str) -> int:
        row = self._connection.execute(
            """SELECT COALESCE(MAX(logical_time), 0) + 1
            FROM agentfabric_s02_runtime_events WHERE workflow_id = %s""",
            (workflow_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("next logical-time query unexpectedly returned no row")
        return int(row[0])

    def claim_next(self, owner: str, lease_seconds: int) -> tuple[str, int] | None:
        _validate_lease_seconds(lease_seconds)
        with self._connection.transaction():
            queued = self._connection.execute(
                """SELECT workflow_id FROM agentfabric_s02_runtime_queue
                WHERE available_at <= clock_timestamp() ORDER BY workflow_id
                FOR UPDATE SKIP LOCKED LIMIT 1"""
            ).fetchone()
            if queued is None:
                return None
            workflow_id = str(queued[0])
            self._connection.execute(
                "DELETE FROM agentfabric_s02_runtime_queue WHERE workflow_id = %s",
                (workflow_id,),
            )
            lease = self._connection.execute(
                """INSERT INTO agentfabric_s02_runtime_leases(
                    workflow_id, owner, fence, expires_at, acknowledged
                ) VALUES (%s, %s, 1, clock_timestamp() + (%s * interval '1 second'), FALSE)
                ON CONFLICT(workflow_id) DO UPDATE SET owner = excluded.owner,
                    fence = agentfabric_s02_runtime_leases.fence + 1,
                    expires_at = excluded.expires_at, acknowledged = FALSE
                WHERE agentfabric_s02_runtime_leases.expires_at <= clock_timestamp()
                RETURNING fence""",
                (workflow_id, owner, lease_seconds),
            ).fetchone()
            if lease is None:
                raise RuntimeError("queued workflow had an unexpired lease")
            return workflow_id, int(lease[0])

    def worker_journal(self, workflow_id: str, fence: int) -> FencedPostgresJournal:
        return FencedPostgresJournal(self, workflow_id, fence)

    def ack(self, workflow_id: str, fence: int) -> None:
        with self._connection.transaction():
            self._assert_current_fence(workflow_id, fence)
            checkpoint = self.checkpoint(workflow_id)
            if checkpoint is None or checkpoint.workflow_state is WorkflowState.RUNNING:
                raise ValueError("only terminal workflow state can be acknowledged")
            self._connection.execute(
                """UPDATE agentfabric_s02_runtime_leases SET acknowledged = TRUE
                WHERE workflow_id = %s AND fence = %s""",
                (workflow_id, fence),
            )

    def reclaim_expired(self, *, limit: int = 100) -> int:
        if limit < 1:
            raise ValueError("reclaim limit must be positive")
        with self._connection.transaction():
            rows = self._connection.execute(
                """SELECT workflow_id FROM agentfabric_s02_runtime_leases
                WHERE acknowledged = FALSE AND expires_at <= clock_timestamp()
                ORDER BY workflow_id FOR UPDATE SKIP LOCKED LIMIT %s""",
                (limit,),
            ).fetchall()
            reclaimed = 0
            for row in rows:
                inserted = self._connection.execute(
                    """INSERT INTO agentfabric_s02_runtime_queue(workflow_id) VALUES (%s)
                    ON CONFLICT(workflow_id) DO NOTHING""",
                    (str(row[0]),),
                )
                reclaimed += int(inserted.rowcount)
        return reclaimed

    def _fenced_append(
        self, workflow_id: str, fence: int, event: Event, checkpoint: WorkflowSnapshot
    ) -> None:
        with self._connection.transaction():
            self._assert_current_fence(workflow_id, fence)
            self._insert(workflow_id, event, checkpoint)

    def _insert(self, workflow_id: str, event: Event, checkpoint: WorkflowSnapshot) -> None:
        expected = self.next_logical_time(workflow_id)
        if event.logical_time != expected or checkpoint.logical_time != event.logical_time:
            raise ValueError("event/checkpoint logical time is not contiguous")
        self._connection.execute(
            """INSERT INTO agentfabric_s02_runtime_events
            VALUES (%s, %s, %s)""",
            (workflow_id, event.logical_time, event.to_json()),
        )
        if self._before_checkpoint is not None:
            self._before_checkpoint(event)
        self._connection.execute(
            """INSERT INTO agentfabric_s02_runtime_checkpoints
            VALUES (%s, %s, %s)
            ON CONFLICT(workflow_id) DO UPDATE SET snapshot_json = excluded.snapshot_json,
                logical_time = excluded.logical_time""",
            (workflow_id, checkpoint.to_json(), event.logical_time),
        )
        self._connection.execute(
            """INSERT INTO agentfabric_s02_runtime_checkpoint_history
            VALUES (%s, %s, %s)""",
            (workflow_id, event.logical_time, checkpoint.to_json()),
        )

    def _assert_current_fence(self, workflow_id: str, fence: int) -> None:
        row = self._connection.execute(
            """SELECT fence, expires_at > clock_timestamp(), acknowledged
            FROM agentfabric_s02_runtime_leases WHERE workflow_id = %s FOR UPDATE""",
            (workflow_id,),
        ).fetchone()
        if row is None or int(row[0]) != fence or not bool(row[1]) or bool(row[2]):
            raise ValueError("stale fence")

    @staticmethod
    def _decode_checkpoint(row: tuple[object, ...] | None) -> WorkflowSnapshot | None:
        if row is None:
            return None
        snapshot = WorkflowSnapshot.from_json(str(row[0]))
        if not isinstance(row[1], int) or snapshot.logical_time != row[1]:
            raise ValueError("checkpoint cursor does not match stored logical time")
        return snapshot


class FencedPostgresJournal:
    """A typed journal that can append only under one current lease fence."""

    def __init__(self, store: PostgresRuntimeStore, workflow_id: str, fence: int) -> None:
        self._store = store
        self._workflow_id = workflow_id
        self._fence = fence

    def create(
        self,
        idempotency_key: str,
        workflow_id: str,
        event: Event,
        checkpoint: WorkflowSnapshot,
        fingerprint: str | None = None,
    ) -> str:
        raise UnfencedAppendError("workflow creation belongs to the admission store")

    def append(self, workflow_id: str, event: Event, checkpoint: WorkflowSnapshot) -> None:
        if workflow_id != self._workflow_id:
            raise ValueError("worker journal cannot append another workflow")
        self._store._fenced_append(workflow_id, self._fence, event, checkpoint)

    def events(self, workflow_id: str) -> tuple[Event, ...]:
        return self._store.events(workflow_id)

    def checkpoint(self, workflow_id: str) -> WorkflowSnapshot | None:
        return self._store.checkpoint(workflow_id)

    def next_logical_time(self, workflow_id: str) -> int:
        return self._store.next_logical_time(workflow_id)


class UnfencedAppendError(RuntimeError):
    """A caller attempted a distributed runtime write without lease authority."""


def _fingerprint(event: Event) -> str:
    return hashlib.sha256(event.to_json().encode("utf-8")).hexdigest()


def _validate_lease_seconds(lease_seconds: int) -> None:
    if lease_seconds <= 0:
        raise ValueError("lease duration must be positive")
