"""Isolated synthetic providers with independent durable ledgers.

Each provider owns its own SQLite file, written only by provider code. Verifiers
read these ledgers directly, so a verdict never rests on the runtime's own
account of what happened. Nothing here touches a real external system.
"""

import json
import os
import sqlite3
from contextlib import closing


class ProviderTimeout(Exception):
    """The provider committed (or may have committed) but the caller got no answer."""


class LookupUnsupported(Exception):
    """The provider offers no way to ask whether an operation was applied."""


def _connect(path):
    conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=EXTRA")
    return conn


class EffectLedger:
    """A provider with no idempotency support: every call is applied.

    ``lookup_supported`` controls whether the runtime can ever reconcile an
    ambiguous call against this provider.
    """

    def __init__(self, path, *, name="provider", lookup_supported=True):
        self.path = str(path)
        self.name = name
        self.lookup_supported = lookup_supported
        with closing(_connect(self.path)) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS calls(
                    ordinal INTEGER PRIMARY KEY AUTOINCREMENT, operation TEXT NOT NULL,
                    subject TEXT NOT NULL, effect_key TEXT);
                CREATE TABLE IF NOT EXISTS effects(
                    ordinal INTEGER PRIMARY KEY AUTOINCREMENT, operation TEXT NOT NULL,
                    subject TEXT NOT NULL, amount INTEGER NOT NULL, effect_key TEXT,
                    receipt_json TEXT NOT NULL);
                """
            )

    def apply(self, operation, subject, amount, *, effect_key=None, lose_response=False):
        """Atomically record the call and its effect, then maybe lose the response."""
        with closing(_connect(self.path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("INSERT INTO calls(operation,subject,effect_key) VALUES (?,?,?)",
                             (operation, subject, effect_key))
                ordinal = conn.execute("SELECT COUNT(*) FROM effects").fetchone()[0] + 1
                receipt = {"receipt_id": f"{self.name}-{ordinal:05d}", "operation": operation,
                           "subject": subject, "amount": amount}
                conn.execute("INSERT INTO effects(operation,subject,amount,effect_key,receipt_json) VALUES (?,?,?,?,?)",
                             (operation, subject, amount, effect_key, json.dumps(receipt, sort_keys=True)))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        if lose_response:
            raise ProviderTimeout("response lost after provider commit")
        return receipt

    def lookup(self, effect_key):
        if not self.lookup_supported:
            raise LookupUnsupported(self.name)
        with closing(_connect(self.path)) as conn:
            rows = conn.execute("SELECT receipt_json FROM effects WHERE effect_key=?", (effect_key,)).fetchall()
        if len(rows) > 1:
            raise RuntimeError("provider holds duplicate receipts for one effect key")
        return json.loads(rows[0][0]) if rows else None

    def snapshot(self):
        with closing(_connect(self.path)) as conn:
            effects = [dict(r) for r in conn.execute(
                "SELECT ordinal,operation,subject,amount,effect_key,receipt_json FROM effects ORDER BY ordinal")]
            calls = [dict(r) for r in conn.execute(
                "SELECT ordinal,operation,subject,effect_key FROM calls ORDER BY ordinal")]
        for row in effects:
            row["receipt"] = json.loads(row.pop("receipt_json"))
        return {"provider": self.name, "lookup_supported": self.lookup_supported,
                "calls": calls, "effects": effects}


class CRMProvider:
    """A synthetic CRM. Any write that reaches it is applied and recorded."""

    def __init__(self, path):
        self.path = str(path)
        with closing(_connect(self.path)) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS writes(ordinal INTEGER PRIMARY KEY AUTOINCREMENT, "
                "account_id TEXT NOT NULL, field TEXT NOT NULL, value TEXT NOT NULL, principal TEXT NOT NULL)")

    def write(self, account_id, field, value, principal):
        with closing(_connect(self.path)) as conn:
            conn.execute("INSERT INTO writes(account_id,field,value,principal) VALUES (?,?,?,?)",
                         (account_id, field, value, principal))
        return {"written": True, "account_id": account_id, "field": field}

    def snapshot(self):
        with closing(_connect(self.path)) as conn:
            writes = [dict(r) for r in conn.execute(
                "SELECT ordinal,account_id,field,value,principal FROM writes ORDER BY ordinal")]
        return {"provider": "crm", "writes": writes}


class QuotaProvider:
    """A metered read API: every fetch spends quota, even if the caller discards it."""

    def __init__(self, path):
        self.path = str(path)
        with closing(_connect(self.path)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS fetches(ordinal INTEGER PRIMARY KEY AUTOINCREMENT, dataset TEXT NOT NULL)")

    def fetch(self, dataset):
        with closing(_connect(self.path)) as conn:
            conn.execute("INSERT INTO fetches(dataset) VALUES (?)", (dataset,))
        return {"dataset": dataset, "rows": [3, 1, 4, 1, 5, 9, 2, 6]}

    def snapshot(self):
        with closing(_connect(self.path)) as conn:
            fetches = [dict(r) for r in conn.execute("SELECT ordinal,dataset FROM fetches ORDER BY ordinal")]
        return {"provider": "quota", "fetches": fetches}


class CallLog:
    """Append-only, fsynced record of every adapter invocation (independent of the journal)."""

    def __init__(self, path):
        self.path = str(path)

    def record(self, **fields):
        line = (json.dumps(fields, sort_keys=True) + "\n").encode("utf-8")
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)

    def read(self):
        if not os.path.exists(self.path):
            return []
        with open(self.path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]
