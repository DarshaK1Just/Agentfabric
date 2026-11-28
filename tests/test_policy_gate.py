import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agentfabric.runtime_evaluation import evaluate_runtime
from examples.runtime_evaluation import FIXTURE


class GateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fixture = {"schema_version": 1, "cases": [
            {"id": "a", "split": "heldout", "input": [9, 3], "expected": 3},
            {"id": "b", "split": "heldout", "input": [2, 2], "expected": 1}]}
        self.file = self.root / "fixture.json"
        self.trace = self.root / "trace.json"
        self.db = self.root / "gate.db"

    def cli(self, command, *args, ok=True):
        p = subprocess.run([sys.executable, "-m", "agentfabric.policy_gate", command,
                            "--db", str(self.db), *map(str, args)], capture_output=True, text=True)
        if ok:
            self.assertEqual(p.returncode, 0, p.stderr)
            return json.loads(p.stdout)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(p.stdout, "")

    def enroll(self):
        self.file.write_text(json.dumps(self.fixture))
        return self.cli("init", "--local-intent", "--fixture", self.file, "--baseline", "reverse",
                        "--candidate", "forward", "--seed", 17)

    def trial(self):
        report = evaluate_runtime(self.fixture, baseline="reverse", candidate="forward",
                                  seed=17, directory=self.root / "trial")
        self.trace.write_text(json.dumps(report))
        return report

    def activate(self, rev=0, ok=True):
        return self.cli("activate", "--local-intent", "--revision", rev,
                        "--trace", self.trace, ok=ok)

    def test_cli_activation_stale_revision_and_rollback(self):
        initial = self.enroll()
        self.trial()
        self.cli("activate", "--revision", 0, "--trace", self.trace, ok=False)
        active = self.activate()
        self.assertEqual((active["revision"], active["active"]), (1, initial["candidate"]))
        self.activate(ok=False)
        self.cli("rollback", "--local-intent", "--revision", 0, ok=False)
        restored = self.cli("rollback", "--local-intent", "--revision", 1)
        self.assertEqual((restored["revision"], restored["active"]), (2, initial["active"]))
        self.assertEqual(self.cli("show"), restored)

    def test_forged_incomplete_and_malformed_reports(self):
        self.enroll()
        report = self.trial()
        for key, value in (("seed", 18), ("cases", []), ("fixture_sha256", "0"*64),
                           ("roles", {}), ("delta_correct", True)):
            self.trace.write_text(json.dumps({**report, key: value}))
            self.activate(ok=False)
        self.trace.write_text('{"seed":17,' + json.dumps(report)[1:])
        self.activate(ok=False)
        self.assertEqual(self.cli("show")["revision"], 0)

    def test_demo_excluded(self):
        self.file.write_text(json.dumps(FIXTURE))
        self.cli("init", "--local-intent", "--fixture", self.file, "--baseline", "reverse",
                 "--candidate", "forward", "--seed", 17, ok=False)
        self.assertFalse(self.db.exists())

    def test_negative_controls(self):
        for name, inputs, expected in (("tie", [[2, 2]], [1]),
                                       ("failure", [[0, 2], [9, 3]], [0, 3]),
                                       ("regression", [[9, 3], [8, 2], [6, 2]], [3, 4, 0]),
                                       ("budget", [[i, 2] for i in range(20, 37)], [i//2 for i in range(20, 37)])):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                self.root = Path(folder)
                self.db, self.file, self.trace = [self.root / f for f in ("gate.db","fixture.json","trace.json")]
                self.fixture["cases"] = [dict(id=str(i), split="heldout", input=v, expected=y)
                                         for i,(v,y) in enumerate(zip(inputs,expected))]
                self.enroll()
                self.trial()
                self.activate(ok=False)
                self.assertEqual(self.cli("show")["revision"], 0)

    def test_process_exit_before_commit_preserves_pointer(self):
        initial = self.enroll()
        self.trial()
        script = """
import os, sqlite3, sys
from unittest.mock import patch
from agentfabric.policy_gate import main
connect = sqlite3.connect
def intercepted(*a, **kw):
    db = connect(*a, **kw)
    db.set_trace_callback(lambda sql: os._exit(71) if sql == 'COMMIT' else None)
    return db
with patch('agentfabric.policy_gate.sqlite3.connect', intercepted):
    main()
"""
        p = subprocess.run([sys.executable, "-c", script, "activate", "--db", str(self.db),
                            "--trace", str(self.trace), "--local-intent", "--revision", "0"])
        self.assertEqual(p.returncode, 71)
        self.assertEqual(self.cli("show"), initial)
        active = self.activate()
        p = subprocess.run([sys.executable, "-c", script, "rollback", "--db", str(self.db),
                            "--local-intent", "--revision", "1"])
        self.assertEqual(p.returncode, 71)
        self.assertEqual(self.cli("show"), active)
        self.assertEqual(self.cli("rollback", "--local-intent", "--revision", 1)["revision"], 2)
