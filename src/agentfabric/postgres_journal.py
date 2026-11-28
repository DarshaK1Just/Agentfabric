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
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_queue (
            workflow_id TEXT PRIMARY KEY, available_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp())"""
        )
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_outbox (
            workflow_id TEXT NOT NULL, effect_key TEXT NOT NULL, payload JSONB NOT NULL,
            PRIMARY KEY(workflow_id, effect_key))"""
        )
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_leases (
            workflow_id TEXT PRIMARY KEY, owner TEXT NOT NULL, fence BIGINT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL)"""
        )
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_checkpoints (
            workflow_id TEXT PRIMARY KEY, payload JSONB NOT NULL)"""
        )

    def reset_for_test(self) -> None:
        self._connection.execute(
            """TRUNCATE agentfabric_s02_events, agentfabric_s02_checkpoints,
            agentfabric_s02_leases, agentfabric_s02_queue, agentfabric_s02_outbox"""
        )

    def claim(self, workflow_id: str, owner: str, lease_seconds: int) -> int:
        with self._connection.transaction():
            row = self._connection.execute(
                """INSERT INTO agentfabric_s02_leases(workflow_id, owner, fence, expires_at)
                VALUES (%s, %s, 1, clock_timestamp() + (%s * interval '1 second'))
                ON CONFLICT(workflow_id) DO UPDATE SET owner = excluded.owner,
                fence = agentfabric_s02_leases.fence + 1, expires_at = excluded.expires_at
                WHERE agentfabric_s02_leases.expires_at <= clock_timestamp()
                RETURNING fence""",
                (workflow_id, owner, lease_seconds),
            ).fetchone()
        if row is None:
            raise ValueError("workflow is already leased")
        return int(row[0])

    def force_claim_for_test(self, workflow_id: str, owner: str, lease_seconds: int) -> int:
        """Test-only stand-in for expiry; never expose to runtime execution."""

        self._connection.execute(
            "UPDATE agentfabric_s02_leases SET expires_at = clock_timestamp() WHERE workflow_id = %s",
            (workflow_id,),
        )
        return self.claim(workflow_id, owner, lease_seconds)

    def enqueue(self, workflow_id: str) -> None:
        self._connection.execute(
            "INSERT INTO agentfabric_s02_queue(workflow_id) VALUES (%s) ON CONFLICT DO NOTHING",
            (workflow_id,),
        )

    def claim_next(self, owner: str, lease_seconds: int) -> tuple[str, int] | None:
        with self._connection.transaction():
            row = self._connection.execute(
                """SELECT workflow_id FROM agentfabric_s02_queue
                WHERE available_at <= clock_timestamp() ORDER BY workflow_id
                FOR UPDATE SKIP LOCKED LIMIT 1"""
            ).fetchone()
            if row is None:
                return None
            workflow_id = str(row[0])
            self._connection.execute(
                "DELETE FROM agentfabric_s02_queue WHERE workflow_id = %s", (workflow_id,)
            )
            fence = self.claim(workflow_id, owner, lease_seconds)
            return workflow_id, fence

    def authorize_effect(self, workflow_id: str, fence: int, effect_key: str, payload: str) -> None:
        with self._connection.transaction():
            row = self._connection.execute(
                "SELECT fence, expires_at > clock_timestamp() FROM agentfabric_s02_leases WHERE workflow_id = %s FOR UPDATE",
                (workflow_id,),
            ).fetchone()
            if row is None or int(row[0]) != fence or not bool(row[1]):
                raise ValueError("stale fence")
            self._connection.execute(
                """INSERT INTO agentfabric_s02_outbox VALUES (%s, %s, %s::jsonb)
                ON CONFLICT(workflow_id, effect_key) DO NOTHING""",
                (workflow_id, effect_key, payload),
            )

    def outbox(self, workflow_id: str) -> tuple[str, ...]:
        rows = self._connection.execute(
            "SELECT payload::text FROM agentfabric_s02_outbox WHERE workflow_id = %s ORDER BY effect_key",
            (workflow_id,),
        ).fetchall()
        return tuple(str(row[0]) for row in rows)

    def fenced_append(
        self, workflow_id: str, fence: int, logical_time: int, event: str, checkpoint: str
    ) -> None:
        with self._connection.transaction():
            row = self._connection.execute(
                "SELECT fence, expires_at > clock_timestamp() FROM agentfabric_s02_leases WHERE workflow_id = %s FOR UPDATE",
                (workflow_id,),
            ).fetchone()
            if row is None or int(row[0]) != fence or not bool(row[1]):
                raise ValueError("stale fence")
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
