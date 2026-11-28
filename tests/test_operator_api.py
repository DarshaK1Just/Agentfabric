import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from agentfabric import Runtime, ToolRegistry
from agentfabric.operator_api import DEADLINE, LIMIT, OperatorClient, OperatorError
from agentfabric.storage import Store


class OperatorIntegration(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "private.db"
        self.client = OperatorClient(self.db)
        self.command = [sys.executable, "-m", "agentfabric.operator_api", "serve", "--db", str(self.db)]

    def request(self, op="inspect"):
        return self.client.request(op, "ns", "one")

    def test_owned_recovery_and_projection(self):
        registry = ToolRegistry()
        registry.register("local", "1", "pure", lambda ctx: "private-result")
        definition = {"schema_version": 1, "name": "sample", "version": "1",
                      "steps": [{"id": "private-step", "kind": "pure", "tool": "local", "version": "1"}]}
        with Runtime(self.db, registry) as runtime:
            runtime.submit("ns", "one", definition, {"secret": "private-input"})
            with self.assertRaisesRegex(OperatorError, "^busy$"):
                self.request()
        # Seed the precise journal boundary a process death leaves after durable start.
        with Store(self.db) as owner:
            owner.append("ns", "one", 1, "PureStarted", {"step_id": "private-step"})
        original = self.db.read_bytes()
        self.assertEqual(self.request("health"), {"seq": 2, "status": "running"})
        projected = {"seq": 2, "status": "running", "step_counts": {"running": 1},
                     "cancel_requested": False}
        self.assertEqual(self.request(), projected)
        self.assertEqual(self.request("replay"), projected)
        self.assertEqual(original, self.db.read_bytes())
        with Runtime(self.db, registry) as runtime:
            state = runtime.run("ns", "one")
        self.assertEqual(self.request("health"), {"seq": state["seq"], "status": "succeeded"})
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE runs SET head_hash='private-corruption'")
        db.close()
        with self.assertRaisesRegex(OperatorError, "^invalid_state$"):
            self.request()

    def test_missing_and_corrupt(self):
        with self.assertRaisesRegex(OperatorError, "^missing_database$"):
            self.request()
        self.assertFalse(self.db.exists())
        with Runtime(self.db):
            pass
        with self.assertRaisesRegex(OperatorError, "^missing_run$"):
            self.request()
        self.db.write_bytes(b"private-invalid-header")
        with self.assertRaisesRegex(OperatorError, "^invalid_state$"):
            self.request()

    def test_protocol(self):
        req = {"v": 1, "op": "inspect", "namespace": "ns", "run_id": "one"}
        for raw in (b"{", b"x" * (LIMIT + 1), b'{"v":1,"v":1}', b'[]',
                    json.dumps(dict(req, db="/private/other")).encode(),
                    json.dumps(dict(req, op="cancel")).encode(),
                    json.dumps(dict(req, v=True)).encode()):
            p = subprocess.run(self.command, input=raw, capture_output=True, timeout=5, check=True)
            self.assertEqual(json.loads(p.stdout), {"v": 1, "error": "bad_request"})
            self.assertEqual(p.stderr, b"")
        self.assertFalse(self.db.exists())

    def test_stalled_frame_deadline_and_cleanup(self):
        with subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as server:
            server.stdin.write(b"{")
            server.stdin.flush()
            server.wait(timeout=DEADLINE + 2)
            self.assertEqual(json.load(server.stdout), {"v": 1, "error": "timeout"})
        with Runtime(self.db):
            pass
