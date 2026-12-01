"""Lock-free, read-only journal access for the API process.

``agentfabric.storage.Store`` takes an exclusive flock even for read-only
opens, so an API process could never inspect a run while a worker owns it. This
reader opens the SQLite file ``mode=ro`` inside a short read transaction and
re-validates the full hash chain with the runtime's own ``verify_history``. It
never writes and never calls adapters.
"""

import sqlite3
from pathlib import Path

from agentfabric.errors import IntegrityError, RunNotFound
from agentfabric.storage import APPLICATION_ID, SCHEMA_VERSION, _decode, verify_history
from agentfabric.codec import digest


class JournalBusy(Exception):
    """The writer held a conflicting lock for longer than the read timeout."""


class JournalReader:
    def __init__(self, path):
        path = Path(path).resolve()
        if not path.exists():
            raise FileNotFoundError(str(path))
        self.path = path
        try:
            self.conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2.0, isolation_level=None)
            self.conn.row_factory = sqlite3.Row
            version = self.conn.execute("PRAGMA user_version").fetchone()[0]
            app_id = self.conn.execute("PRAGMA application_id").fetchone()[0]
        except sqlite3.OperationalError as exc:
            raise JournalBusy(str(exc)) from None
        if version != SCHEMA_VERSION or app_id != APPLICATION_ID:
            self.conn.close()
            raise IntegrityError("An initialized AgentFabric database is required")

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _snapshot(self, namespace, run_id):
        try:
            self.conn.execute("BEGIN")
            row = self.conn.execute(
                "SELECT * FROM runs WHERE namespace=? AND run_id=?", (namespace, run_id)).fetchone()
            if row is None:
                raise RunNotFound("Run does not exist")
            rows = self.conn.execute(
                "SELECT * FROM events WHERE namespace=? AND run_id=? ORDER BY seq", (namespace, run_id)).fetchall()
            checkpoints = self.conn.execute(
                "SELECT * FROM checkpoints WHERE namespace=? AND run_id=? ORDER BY seq", (namespace, run_id)).fetchall()
            self.conn.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise JournalBusy(str(exc)) from None
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        history = [{"seq": r["seq"], "kind": r["kind"], "payload": _decode(r["payload_json"]),
                    "previous_hash": r["previous_hash"], "hash": r["hash"]} for r in rows]
        return row, history, checkpoints

    def replay(self, namespace, run_id, *, use_checkpoint=True):
        row, history, checkpoints = self._snapshot(namespace, run_id)
        checkpoint = checkpoints[-1] if (use_checkpoint and checkpoints) else None
        return verify_history(namespace, run_id, row, history, checkpoint, None)

    def events(self, namespace, run_id):
        row, history, _ = self._snapshot(namespace, run_id)
        verify_history(namespace, run_id, row, history, None, None)
        return history

    def checkpoints(self, namespace, run_id):
        row, history, checkpoints = self._snapshot(namespace, run_id)
        verify_history(namespace, run_id, row, history, None, None)
        result = []
        for cp in checkpoints:
            snapshot = _decode(cp["state_json"])
            result.append({"seq": cp["seq"], "prefix_hash": cp["prefix_hash"],
                           "state_hash": cp["state_hash"], "state_verified": cp["state_hash"] == digest(snapshot)})
        return result

    def head(self, namespace, run_id):
        row, history, _ = self._snapshot(namespace, run_id)
        verify_history(namespace, run_id, row, history, None, None)
        return {"seq": row["seq"], "head_hash": row["head_hash"]}
