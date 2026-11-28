"""SQLite implementation of the S01 journal port.

Each write persists one immutable event and its resulting materialized
checkpoint in the same immediate transaction.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from pathlib import Path

from agentfabric.models import Event
from agentfabric.replay import WorkflowSnapshot, replay


class IdempotencyConflict(ValueError):
    """A duplicate request key carried a different durable creation intent."""


class SQLiteJournal:
    """A local durable Journal adapter; not a distributed ownership mechanism."""

    def __init__(
        self,
        path: Path,
        *,
        before_commit: Callable[[Event], None] | None = None,
        after_commit: Callable[[Event], None] | None = None,
    ) -> None:
        self._connection = sqlite3.connect(path, isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        self._before_commit = before_commit
        self._after_commit = after_commit
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS events (
                workflow_id TEXT NOT NULL,
                logical_time INTEGER NOT NULL,
                event_json TEXT NOT NULL,
                PRIMARY KEY (workflow_id, logical_time)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS checkpoints (
                workflow_id TEXT PRIMARY KEY,
                snapshot_json TEXT NOT NULL,
                logical_time INTEGER NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS idempotency (
                idempotency_key TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL UNIQUE,
                fingerprint TEXT
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS checkpoint_history (
                workflow_id TEXT NOT NULL,
                logical_time INTEGER NOT NULL,
                snapshot_json TEXT NOT NULL,
                PRIMARY KEY (workflow_id, logical_time)
            ) WITHOUT ROWID;
            """
        )
        rows = self._connection.execute("PRAGMA table_info(idempotency)")
        columns = {str(row[1]) for row in rows}
        if "fingerprint" not in columns:
            self._connection.execute("ALTER TABLE idempotency ADD COLUMN fingerprint TEXT")

    def __enter__(self) -> SQLiteJournal:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._connection.close()

    def create(
        self,
        idempotency_key: str,
        workflow_id: str,
        event: Event,
        checkpoint: WorkflowSnapshot,
        fingerprint: str | None = None,
    ) -> str:
        intent = fingerprint or _fingerprint(event)
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            existing = self._connection.execute(
                "SELECT workflow_id, fingerprint FROM idempotency WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                existing_intent = existing["fingerprint"]
                if existing_intent is None:
                    existing_intent = _fingerprint(self.events(str(existing["workflow_id"]))[0])
                if str(existing_intent) != intent:
                    raise IdempotencyConflict("idempotency key conflicts with durable intent")
                self._connection.execute("COMMIT")
                return str(existing["workflow_id"])
            self._connection.execute(
                """INSERT INTO idempotency(
                    idempotency_key, workflow_id, fingerprint
                ) VALUES (?, ?, ?)""",
                (idempotency_key, workflow_id, intent),
            )
            self._insert(workflow_id, event, checkpoint)
            self._connection.execute("COMMIT")
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        self._after(event)
        return workflow_id

    def append(self, workflow_id: str, event: Event, checkpoint: WorkflowSnapshot) -> None:
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            self._insert(workflow_id, event, checkpoint)
            self._connection.execute("COMMIT")
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        self._after(event)

    def _insert(self, workflow_id: str, event: Event, checkpoint: WorkflowSnapshot) -> None:
        expected = self.next_logical_time(workflow_id)
        if event.logical_time != expected or checkpoint.logical_time != event.logical_time:
            raise ValueError("event/checkpoint logical time is not contiguous")
        if self._before_commit is not None:
            self._before_commit(event)
        self._connection.execute(
            "INSERT INTO events(workflow_id, logical_time, event_json) VALUES (?, ?, ?)",
            (workflow_id, event.logical_time, event.to_json()),
        )
        self._connection.execute(
            """INSERT INTO checkpoints(
                workflow_id, snapshot_json, logical_time
            ) VALUES (?, ?, ?)
            ON CONFLICT(workflow_id) DO UPDATE SET
                snapshot_json = excluded.snapshot_json,
                logical_time = excluded.logical_time""",
            (workflow_id, checkpoint.to_json(), event.logical_time),
        )
        self._connection.execute(
            """INSERT INTO checkpoint_history(
                workflow_id, logical_time, snapshot_json
            ) VALUES (?, ?, ?)""",
            (workflow_id, event.logical_time, checkpoint.to_json()),
        )

    def _after(self, event: Event) -> None:
        if self._after_commit is not None:
            self._after_commit(event)

    def events(self, workflow_id: str) -> tuple[Event, ...]:
        rows = self._connection.execute(
            "SELECT event_json FROM events WHERE workflow_id = ? ORDER BY logical_time",
            (workflow_id,),
        ).fetchall()
        return tuple(Event.from_json(str(row["event_json"])) for row in rows)

    def checkpoint(self, workflow_id: str) -> WorkflowSnapshot | None:
        row = self._connection.execute(
            "SELECT snapshot_json, logical_time FROM checkpoints WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()
        return self._decode_checkpoint(row)

    def checkpoint_at(self, workflow_id: str, logical_time: int) -> WorkflowSnapshot | None:
        row = self._connection.execute(
            """SELECT snapshot_json, logical_time FROM checkpoint_history
            WHERE workflow_id = ? AND logical_time = ?""",
            (workflow_id, logical_time),
        ).fetchone()
        checkpoint = self._decode_checkpoint(row)
        if checkpoint is None:
            return None
        prefix = tuple(
            event
            for event in self.events(workflow_id)
            if event.logical_time <= logical_time
        )
        if checkpoint != replay(workflow_id, prefix):
            raise ValueError("checkpoint does not match deterministic replay")
        return checkpoint

    def next_logical_time(self, workflow_id: str) -> int:
        row = self._connection.execute(
            """SELECT COALESCE(MAX(logical_time), 0) + 1 AS next_time
            FROM events WHERE workflow_id = ?""",
            (workflow_id,),
        ).fetchone()
        return int(row["next_time"])

    def _decode_checkpoint(self, row: sqlite3.Row | None) -> WorkflowSnapshot | None:
        if row is None:
            return None
        snapshot = WorkflowSnapshot.from_json(str(row["snapshot_json"]))
        if snapshot.logical_time != int(row["logical_time"]):
            raise ValueError("checkpoint cursor does not match stored logical time")
        return snapshot


def _fingerprint(event: Event) -> str:
    return hashlib.sha256(event.to_json().encode("utf-8")).hexdigest()
