"""Deterministic regressions reproduced from PR #1 review hypotheses."""

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from agentfabric import Runtime, ToolRegistry
from agentfabric.codec import canonical
from agentfabric.errors import IntegrityError, ValidationError

try:
    from .crash_worker import ledger_rows, record_effect
except ImportError:
    from crash_worker import ledger_rows, record_effect


def definition():
    return {"schema_version": 1, "name": "audit", "version": "1", "steps": [
        {"id": "effect", "tool": "ledger", "version": "1", "kind": "effect"},
    ]}


class Pr1AuditRegressions(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "runtime.db"
        self.ledger = Path(self.temporary.name) / "provider.db"

    def test_canonical_rejects_expansion_before_full_json_encoding(self):
        value = ["x" * 64] * 100
        with patch("agentfabric.codec.json.dumps", side_effect=AssertionError("encoded whole value")):
            with self.assertRaises(ValidationError):
                canonical(value, max_bytes=128)
        encoded = canonical({"x": "y"}, max_bytes=9)
        self.assertEqual(encoded, '{"x":"y"}')

    def test_stale_not_applied_evidence_cannot_clear_later_uncertain_attempt(self):
        calls = []

        def provider(context):
            calls.append(context.effect_key)
            if len(calls) == 1:
                raise RuntimeError("no external request")
            record_effect(self.ledger, context)
            raise RuntimeError("response lost after effect")

        registry = ToolRegistry()
        registry.register("ledger", "1", "effect", provider)
        with Runtime(self.database, registry) as runtime:
            runtime.submit("team", "run", definition(), {})
            first = runtime.run("team", "run")
            key = first["steps"]["effect"]["effect_key"]
            runtime.resolve_effect("team", "run", "effect", key, attempt=1, outcome="not_applied",
                                   evidence={"source": "provider", "reference": "attempt-1"})
            second = runtime.run("team", "run")
            self.assertEqual(second["status"], "uncertain")
            before = runtime.events("team", "run")
            with self.assertRaises(ValidationError):
                runtime.resolve_effect("team", "run", "effect", key, attempt=1, outcome="not_applied",
                                       evidence={"source": "provider", "reference": "attempt-1"})
            self.assertEqual(runtime.events("team", "run"), before)
            self.assertEqual(runtime.replay("team", "run")["status"], "uncertain")
        self.assertEqual(calls, [key, key])
        self.assertEqual(len(ledger_rows(self.ledger)), 1)

    def test_foreign_table_or_view_never_initializes_database(self):
        for statement in ("CREATE TABLE sqliteCache (value TEXT)",
                          "CREATE VIEW outsider AS SELECT 1 AS value"):
            with self.subTest(statement=statement):
                path = self.database.with_name(str(abs(hash(statement))) + ".db")
                with sqlite3.connect(path) as connection:
                    connection.execute(statement)
                    before_version = connection.execute("PRAGMA user_version").fetchone()[0]
                    before_application = connection.execute("PRAGMA application_id").fetchone()[0]
                with self.assertRaises(IntegrityError):
                    Runtime(path)
                with sqlite3.connect(path) as connection:
                    self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], before_version)
                    self.assertEqual(connection.execute("PRAGMA application_id").fetchone()[0], before_application)
                    self.assertIsNotNone(connection.execute(
                        "SELECT name FROM sqlite_master WHERE name IN ('sqliteCache', 'outsider')"
                    ).fetchone())

    def test_fractional_checkpoint_sequence_fails_closed(self):
        registry = ToolRegistry()
        registry.register("ledger", "1", "effect", lambda _: {"receipt": 1})
        with Runtime(self.database, registry) as runtime:
            runtime.submit("team", "run", definition(), {})
            runtime.run("team", "run")
        with sqlite3.connect(self.database) as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute(
                "INSERT INTO checkpoints VALUES (?,?,?,?,?,?)",
                ("team", "run", 1.5, "0" * 64, json.dumps({}), "0" * 64),
            )
        with Runtime(self.database, registry) as runtime:
            with self.assertRaises(IntegrityError):
                runtime.replay("team", "run")
            self.assertEqual(runtime.replay("team", "run", use_checkpoint=False)["status"], "succeeded")

    def test_ledger_reader_handles_uri_special_path_characters(self):
        from tests.crash_worker import ledger_rows

        folder = Path(self.temporary.name) / "hash # plus + percent % question ?"
        folder.mkdir()
        ledger = folder / "provider #1.db"
        registry = ToolRegistry()
        registry.register("ledger", "1", "effect", lambda context: record_effect(ledger, context))
        with Runtime(folder / "runtime.db", registry) as runtime:
            runtime.submit("team", "run", definition(), {})
            self.assertEqual(runtime.run("team", "run")["status"], "succeeded")
            expected_effect_key = runtime.replay("team", "run")["steps"]["effect"]["effect_key"]
        rows = ledger_rows(ledger)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["effect_key"], expected_effect_key)


if __name__ == "__main__":
    unittest.main()
