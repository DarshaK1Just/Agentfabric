"""Minimal PostgreSQL event/checkpoint transaction for the S02 vertical slice."""

from __future__ import annotations

import psycopg


class PostgresJournal:
    def __init__(self, dsn: str, *, queue_capacity: int = 1_000) -> None:
        if queue_capacity < 1:
            raise ValueError("queue capacity must be positive")
        self._queue_capacity = queue_capacity
        self._connection = psycopg.connect(dsn, autocommit=True)
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_events (
            workflow_id TEXT NOT NULL, logical_time BIGINT NOT NULL, payload JSONB NOT NULL,
            PRIMARY KEY(workflow_id, logical_time))"""
        )
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_queue (
            workflow_id TEXT PRIMARY KEY,
            available_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp())"""
        )
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_outbox (
            workflow_id TEXT NOT NULL, effect_key TEXT NOT NULL, payload JSONB NOT NULL,
            PRIMARY KEY(workflow_id, effect_key))"""
        )
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_effect_results (
            workflow_id TEXT NOT NULL, effect_key TEXT NOT NULL, payload JSONB NOT NULL,
            PRIMARY KEY(workflow_id, effect_key),
            FOREIGN KEY(workflow_id, effect_key)
                REFERENCES agentfabric_s02_outbox(workflow_id, effect_key))"""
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
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_retry_counters (
            workflow_id TEXT PRIMARY KEY, attempts BIGINT NOT NULL)"""
        )
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS agentfabric_s02_retry_schedules (
            workflow_id TEXT NOT NULL, fence BIGINT NOT NULL, attempt BIGINT NOT NULL,
            PRIMARY KEY(workflow_id, fence))"""
        )

    def reset_for_test(self) -> None:
        self._connection.execute(
            """TRUNCATE agentfabric_s02_events, agentfabric_s02_checkpoints,
            agentfabric_s02_leases, agentfabric_s02_queue,
            agentfabric_s02_effect_results, agentfabric_s02_outbox,
            agentfabric_s02_retry_schedules, agentfabric_s02_retry_counters"""
        )

    def claim(self, workflow_id: str, owner: str, lease_seconds: int) -> int:
        self._validate_lease_seconds(lease_seconds)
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
            """UPDATE agentfabric_s02_leases SET expires_at = clock_timestamp()
            WHERE workflow_id = %s""",
            (workflow_id,),
        )
        return self.claim(workflow_id, owner, lease_seconds)

    def renew(self, workflow_id: str, fence: int, lease_seconds: int) -> int:
        """Extend only the current, unexpired lease using PostgreSQL's clock."""

        self._validate_lease_seconds(lease_seconds)
        with self._connection.transaction():
            self._assert_current_fence(workflow_id, fence)
            row = self._connection.execute(
                """UPDATE agentfabric_s02_leases
                SET expires_at = clock_timestamp() + (%s * interval '1 second')
                WHERE workflow_id = %s AND fence = %s RETURNING fence""",
                (lease_seconds, workflow_id, fence),
            ).fetchone()
        if row is None:
            raise ValueError("stale fence")
        return int(row[0])

    def enqueue(self, workflow_id: str) -> None:
        with self._connection.transaction():
            existing = self._connection.execute(
                "SELECT 1 FROM agentfabric_s02_queue WHERE workflow_id = %s",
                (workflow_id,),
            ).fetchone()
            if existing is not None:
                return
            self._reserve_queue_slot()
            self._connection.execute(
                "INSERT INTO agentfabric_s02_queue(workflow_id) VALUES (%s)",
                (workflow_id,),
            )

    def schedule_retry(
        self, workflow_id: str, fence: int, delay_seconds: int, *, max_attempts: int
    ) -> int:
        """Durably schedule one fenced retry, preserving an attempt budget."""

        if delay_seconds < 0:
            raise ValueError("retry delay must not be negative")
        if max_attempts < 1:
            raise ValueError("retry budget must be positive")
        with self._connection.transaction():
            existing = self._connection.execute(
                """SELECT attempt FROM agentfabric_s02_retry_schedules
                WHERE workflow_id = %s AND fence = %s FOR UPDATE""",
                (workflow_id, fence),
            ).fetchone()
            if existing is not None:
                return int(existing[0])
            self._assert_current_fence(workflow_id, fence)
            counter = self._connection.execute(
                """SELECT attempts FROM agentfabric_s02_retry_counters
                WHERE workflow_id = %s FOR UPDATE""",
                (workflow_id,),
            ).fetchone()
            attempt = 1 if counter is None else int(counter[0]) + 1
            if attempt > max_attempts:
                raise RetryBudgetExhausted("retry budget exhausted")
            self._reserve_queue_slot()
            self._connection.execute(
                """INSERT INTO agentfabric_s02_retry_counters VALUES (%s, %s)
                ON CONFLICT(workflow_id) DO UPDATE SET attempts = excluded.attempts""",
                (workflow_id, attempt),
            )
            self._connection.execute(
                """INSERT INTO agentfabric_s02_retry_schedules VALUES (%s, %s, %s)""",
                (workflow_id, fence, attempt),
            )
            self._connection.execute(
                """INSERT INTO agentfabric_s02_queue(workflow_id, available_at)
                VALUES (%s, clock_timestamp() + (%s * interval '1 second'))""",
                (workflow_id, delay_seconds),
            )
            self._connection.execute(
                """UPDATE agentfabric_s02_leases SET expires_at = clock_timestamp()
                WHERE workflow_id = %s AND fence = %s""",
                (workflow_id, fence),
            )
        return attempt

    def claim_next(self, owner: str, lease_seconds: int) -> tuple[str, int] | None:
        self._validate_lease_seconds(lease_seconds)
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
            self._assert_current_fence(workflow_id, fence)
            existing = self._connection.execute(
                """SELECT payload = %s::jsonb FROM agentfabric_s02_outbox
                WHERE workflow_id = %s AND effect_key = %s FOR UPDATE""",
                (payload, workflow_id, effect_key),
            ).fetchone()
            if existing is None:
                self._connection.execute(
                    "INSERT INTO agentfabric_s02_outbox VALUES (%s, %s, %s::jsonb)",
                    (workflow_id, effect_key, payload),
                )
            elif not bool(existing[0]):
                raise ValueError("effect intent conflicts with durable intent")

    def record_effect_result(
        self, workflow_id: str, fence: int, effect_key: str, payload: str
    ) -> None:
        with self._connection.transaction():
            self._assert_current_fence(workflow_id, fence)
            intended = self._connection.execute(
                """SELECT 1 FROM agentfabric_s02_outbox
                WHERE workflow_id = %s AND effect_key = %s FOR UPDATE""",
                (workflow_id, effect_key),
            ).fetchone()
            if intended is None:
                raise ValueError("effect result has no durable intent")
            existing = self._connection.execute(
                """SELECT payload = %s::jsonb FROM agentfabric_s02_effect_results
                WHERE workflow_id = %s AND effect_key = %s FOR UPDATE""",
                (payload, workflow_id, effect_key),
            ).fetchone()
            if existing is None:
                self._connection.execute(
                    "INSERT INTO agentfabric_s02_effect_results VALUES (%s, %s, %s::jsonb)",
                    (workflow_id, effect_key, payload),
                )
            elif not bool(existing[0]):
                raise ValueError("effect result conflicts with durable result")

    def outbox(self, workflow_id: str) -> tuple[str, ...]:
        rows = self._connection.execute(
            """SELECT payload::text FROM agentfabric_s02_outbox
            WHERE workflow_id = %s ORDER BY effect_key""",
            (workflow_id,),
        ).fetchall()
        return tuple(str(row[0]) for row in rows)

    def pending_effects(self, workflow_id: str) -> tuple[str, ...]:
        rows = self._connection.execute(
            """SELECT intent.effect_key FROM agentfabric_s02_outbox AS intent
            LEFT JOIN agentfabric_s02_effect_results AS result
            USING(workflow_id, effect_key)
            WHERE intent.workflow_id = %s AND result.effect_key IS NULL
            ORDER BY intent.effect_key""",
            (workflow_id,),
        ).fetchall()
        return tuple(str(row[0]) for row in rows)

    def fenced_append(
        self, workflow_id: str, fence: int, logical_time: int, event: str, checkpoint: str
    ) -> None:
        with self._connection.transaction():
            self._assert_current_fence(workflow_id, fence)
            expected = self._connection.execute(
                """SELECT COALESCE(MAX(logical_time), 0) + 1
                FROM agentfabric_s02_events WHERE workflow_id = %s""",
                (workflow_id,),
            ).fetchone()
            if expected is None or logical_time != int(expected[0]):
                raise ValueError("event logical time is not contiguous")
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
            """SELECT payload::text FROM agentfabric_s02_events
            WHERE workflow_id = %s ORDER BY logical_time""",
            (workflow_id,),
        ).fetchall()
        return tuple(str(row[0]) for row in rows)

    def checkpoint(self, workflow_id: str) -> str | None:
        row = self._connection.execute(
            """SELECT payload::text FROM agentfabric_s02_checkpoints
            WHERE workflow_id = %s""",
            (workflow_id,),
        ).fetchone()
        return None if row is None else str(row[0])

    def _assert_current_fence(self, workflow_id: str, fence: int) -> None:
        row = self._connection.execute(
            """SELECT fence, expires_at > clock_timestamp()
            FROM agentfabric_s02_leases WHERE workflow_id = %s FOR UPDATE""",
            (workflow_id,),
        ).fetchone()
        if row is None or int(row[0]) != fence or not bool(row[1]):
            raise ValueError("stale fence")

    def _reserve_queue_slot(self) -> None:
        self._connection.execute("LOCK TABLE agentfabric_s02_queue IN SHARE ROW EXCLUSIVE MODE")
        queued = self._connection.execute("SELECT COUNT(*) FROM agentfabric_s02_queue").fetchone()
        if queued is None or int(queued[0]) >= self._queue_capacity:
            raise CapacityExceeded("queue capacity exceeded")

    @staticmethod
    def _validate_lease_seconds(lease_seconds: int) -> None:
        if lease_seconds <= 0:
            raise ValueError("lease duration must be positive")


class CapacityExceeded(ValueError):
    """The bounded ready queue cannot accept a new workflow."""


class RetryBudgetExhausted(ValueError):
    """A workflow has consumed its configured durable retry budget."""
