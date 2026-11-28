"""Minimal PostgreSQL event/checkpoint transaction for the S02 vertical slice."""

from __future__ import annotations

import psycopg


class PostgresJournal:
    def __init__(self, dsn: str) -> None:
        self._connection = psycopg.connect(dsn, autocommit=True)
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_events (
            workflow_id TEXT NOT NULL, logical_time BIGINT NOT NULL, payload JSONB NOT NULL,
            PRIMARY KEY(workflow_id, logical_time))"""
        )
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_checkpoints (
            workflow_id TEXT PRIMARY KEY, payload JSONB NOT NULL)"""
        )

    def reset_for_test(self) -> None:
        self._connection.execute("TRUNCATE agentfabric_s02_events, agentfabric_s02_checkpoints")

    def append(self, workflow_id: str, logical_time: int, event: str, checkpoint: str) -> None:
        with self._connection.transaction():
            self._connection.execute(
                "INSERT INTO agentfabric_s02_events VALUES (%s, %s, %s::jsonb)",
                (workflow_id, logical_time, event),
            )
            self._connection.execute(
                """INSERT INTO agentfabric_s02_checkpoints VALUES (%s, %s::jsonb)
                ON CONFLICT(workflow_id) DO UPDATE SET payload = excluded.payload""",
                (workflow_id, checkpoint),
            )

    def events(self, workflow_id: str) -> tuple[str, ...]:
        rows = self._connection.execute(
            "SELECT payload::text FROM agentfabric_s02_events WHERE workflow_id = %s ORDER BY logical_time",
            (workflow_id,),
        ).fetchall()
        return tuple(str(row[0]) for row in rows)

    def checkpoint(self, workflow_id: str) -> str | None:
        row = self._connection.execute(
            "SELECT payload::text FROM agentfabric_s02_checkpoints WHERE workflow_id = %s", (workflow_id,)
        ).fetchone()
        return None if row is None else str(row[0])
