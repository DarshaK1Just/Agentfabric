"""SQLite implementation of the S01 journal port.

Each write persists one immutable event and its resulting materialized
checkpoint in the same immediate transaction.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from agentfabric.models import Event
from agentfabric.replay import WorkflowSnapshot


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
                workflow_id TEXT NOT NULL UNIQUE
            ) WITHOUT ROWID;
            """
        )

    def __enter__(self) -> SQLiteJournal:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._connection.close()

    def create(
        self, idempotency_key: str, workflow_id: str, event: Event, checkpoint: WorkflowSnapshot
    ) -> str:
        existing = self._connection.execute(
            "SELECT workflow_id FROM idempotency WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        if existing is not None:
            return str(existing["workflow_id"])
        self._write(workflow_id, event, checkpoint, idempotency_key)
        return workflow_id

    def append(self, workflow_id: str, event: Event, checkpoint: WorkflowSnapshot) -> None:
        self._write(workflow_id, event, checkpoint, None)

    def _write(
        self,
        workflow_id: str,
        event: Event,
        checkpoint: WorkflowSnapshot,
        idempotency_key: str | None,
    ) -> None:
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            if idempotency_key is not None:
                self._connection.execute(
                    "INSERT INTO idempotency(idempotency_key, workflow_id) VALUES (?, ?)",
                    (idempotency_key, workflow_id),
                )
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
            if self._before_commit is not None:
                self._before_commit(event)
            self._connection.execute("COMMIT")
            if self._after_commit is not None:
                self._after_commit(event)
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise

    def events(self, workflow_id: str) -> tuple[Event, ...]:
        rows = self._connection.execute(
            "SELECT event_json FROM events WHERE workflow_id = ? ORDER BY logical_time",
            (workflow_id,),
        ).fetchall()
        return tuple(Event.from_json(str(row["event_json"])) for row in rows)

    def checkpoint(self, workflow_id: str) -> WorkflowSnapshot | None:
        row = self._connection.execute(
            "SELECT snapshot_json FROM checkpoints WHERE workflow_id = ?", (workflow_id,)
        ).fetchone()
        return None if row is None else WorkflowSnapshot.from_json(str(row["snapshot_json"]))
