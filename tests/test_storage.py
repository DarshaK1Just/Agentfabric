import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agentfabric.codec import canonical, digest
from agentfabric.errors import IdentityConflict, IntegrityError, InvalidTransition, RuntimeBusy, RunNotFound
from agentfabric.storage import Store


def definition():
    return {"schema_version": 1, "name": "storage", "version": "1", "steps": [
        {"id": "one", "tool": "echo", "version": "1", "kind": "pure"},
        {"id": "two", "tool": "echo", "version": "1", "kind": "pure"},
    ]}


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "runtime.db"
        self.store = Store(self.path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def admit(self, inputs=None):
        return self.store.admit("test", "r1", definition(), inputs if inputs is not None else {"x": 1})

    def append(self, kind, payload):
        state = self.store.replay("test", "r1")
        return self.store.append("test", "r1", state["seq"], kind, payload)

    def test_requested_durability_settings_are_active(self):
        self.assertEqual(self.store.connection.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        self.assertEqual(self.store.connection.execute("PRAGMA synchronous").fetchone()[0], 3)
        self.assertEqual(self.store.connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_admission_is_idempotent_after_reopen(self):
        original = self.admit({"a": 1, "b": 2})
        self.store.close()
        self.store = Store(self.path)
        again = self.admit({"b": 2, "a": 1})
        self.assertEqual(original, again)
        self.assertEqual(len(self.store.events("test", "r1")), 1)

    def test_same_id_changed_input_and_definition_reject_without_mutation(self):
        self.admit()
        before = self.store.events("test", "r1")
        with self.assertRaises(IdentityConflict):
            self.admit({"x": True})
        altered = definition()
        altered["version"] = "2"
        with self.assertRaises(IdentityConflict):
            self.store.admit("test", "r1", altered, {"x": 1})
        self.assertEqual(before, self.store.events("test", "r1"))

    def test_namespaces_scope_identity(self):
        self.admit()
        other = self.store.admit("other", "r1", definition(), {"x": 9})
        self.assertEqual(other["inputs"], {"x": 9})
        self.assertEqual(self.store.replay("test", "r1")["inputs"], {"x": 1})

    def test_expected_sequence_prevents_stale_append(self):
        self.admit()
        self.append("PureStarted", {"step_id": "one"})
        with self.assertRaises(InvalidTransition):
            self.store.append("test", "r1", 1, "PureStarted", {"step_id": "one"})
        self.assertEqual(self.store.replay("test", "r1")["seq"], 2)

    def test_projection_update_failure_rolls_back_event_and_state(self):
        self.admit()
        self.store.connection.execute("CREATE TRIGGER reject_update BEFORE UPDATE ON runs BEGIN SELECT RAISE(ABORT, 'injected'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.append("PureStarted", {"step_id": "one"})
        self.store.connection.execute("DROP TRIGGER reject_update")
        self.assertEqual(self.store.replay("test", "r1")["status"], "pending")
        self.assertEqual(len(self.store.events("test", "r1")), 1)

    def test_historical_checkpoint_plus_nonempty_suffix_equals_full_replay(self):
        self.admit()
        self.append("PureStarted", {"step_id": "one"})
        self.append("StepSucceeded", {"step_id": "one", "result": {"answer": 42}})
        self.append("PureStarted", {"step_id": "two"})
        self.append("StepSucceeded", {"step_id": "two", "result": [1, 2]})
        checkpoint = self.store.checkpoint("test", "r1", at_seq=2)
        self.assertEqual(checkpoint["seq"], 2)
        self.assertEqual(checkpoint["state"]["steps"]["one"]["status"], "running")
        before = self.store.connection.total_changes
        via_checkpoint = self.store.replay("test", "r1", use_checkpoint=True)
        full = self.store.replay("test", "r1", use_checkpoint=False)
        self.assertEqual(full, via_checkpoint)
        self.assertEqual(full["steps"]["one"]["result"], {"answer": 42})
        self.assertEqual(full["status"], "succeeded")
        self.assertEqual(self.store.connection.total_changes, before)

    def test_forged_checkpoint_with_recomputed_own_digest_is_rejected(self):
        self.admit()
        self.append("PureStarted", {"step_id": "one"})
        self.append("StepSucceeded", {"step_id": "one", "result": "done"})
        self.store.checkpoint("test", "r1")
        self.append("PureStarted", {"step_id": "two"})
        self.append("StepSucceeded", {"step_id": "two", "result": "done-two"})
        row = self.store.connection.execute("SELECT state_json FROM checkpoints").fetchone()
        forged = json.loads(row[0])
        forged["steps"]["two"]["result"] = "forged"
        self.store.connection.execute("UPDATE checkpoints SET state_json=?,state_hash=?", (canonical(forged), digest(forged)))
        with self.assertRaises(IntegrityError):
            self.store.replay("test", "r1")

    def test_event_gap_and_payload_tamper_are_rejected(self):
        self.admit()
        self.append("PureStarted", {"step_id": "one"})
        self.store.connection.execute("UPDATE events SET payload_json='{}' WHERE seq=2")
        with self.assertRaises(IntegrityError):
            self.store.replay("test", "r1")

    def test_missing_event_is_rejected_even_with_an_intact_projection(self):
        self.admit()
        self.append("PureStarted", {"step_id": "one"})
        self.append("StepSucceeded", {"step_id": "one", "result": "done"})
        self.store.connection.execute("DELETE FROM events WHERE seq=2")
        with self.assertRaises(IntegrityError):
            self.store.replay("test", "r1")

    def test_projection_mismatch_is_rejected(self):
        self.admit()
        self.store.connection.execute("UPDATE runs SET state_json='{}'")
        with self.assertRaises(IntegrityError):
            self.store.replay("test", "r1")

    def test_committed_definition_column_mismatch_is_rejected(self):
        self.admit()
        altered = definition()
        altered["version"] = "changed"
        self.store.connection.execute("UPDATE runs SET definition_json=?", (canonical(altered),))
        with self.assertRaises(IntegrityError):
            self.store.replay("test", "r1")

    def test_only_one_live_owner_and_release_on_close(self):
        with self.assertRaises(RuntimeBusy):
            Store(self.path)
        self.store.close()
        self.store = Store(self.path)
        self.admit()

    def test_checkpoint_bounds_and_missing_run(self):
        self.admit()
        for seq in [0, 2, True]:
            with self.subTest(seq=seq), self.assertRaises((ValueError, InvalidTransition)):
                self.store.checkpoint("test", "r1", at_seq=seq)
        with self.assertRaises(RunNotFound):
            self.store.replay("test", "missing")

    def test_unknown_database_schema_is_not_mutated(self):
        self.store.close()
        with sqlite3.connect(self.path) as connection:
            connection.execute("PRAGMA user_version=99")
        with self.assertRaises(IntegrityError):
            Store(self.path)
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 99)

    def test_unrelated_database_is_not_claimed(self):
        other = Path(self.tmp.name) / "unrelated.db"
        with sqlite3.connect(other) as connection:
            connection.execute("CREATE TABLE existing (value TEXT)")
        with self.assertRaises(IntegrityError):
            Store(other)


if __name__ == "__main__":
    unittest.main()
