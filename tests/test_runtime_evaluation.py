import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agentfabric import Runtime
from agentfabric.codec import digest
from agentfabric.errors import ValidationError
from agentfabric.runtime_evaluation import evaluate_runtime
from examples.runtime_evaluation import FIXTURE


class RuntimeEvaluationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def compare(self, directory, fixture=FIXTURE, candidate="reverse"):
        return evaluate_runtime(fixture, baseline="forward", candidate=candidate,
                                seed=17, directory=self.root / directory)

    def test_negative_control_persisted_inputs_and_replay(self):
        report = self.compare("ab")
        self.assertEqual(report["schema_version"], 2)
        self.assertEqual(report["roles"]["baseline"]["counts"],
                         dict(correct=3, wrong_outcome=0, execution_failure=0, usage_units=3))
        self.assertEqual(report["roles"]["candidate"]["counts"],
                         dict(correct=1, wrong_outcome=1, execution_failure=1, usage_units=3))
        self.assertEqual(report["delta_correct"], -2)
        for role in ("baseline", "candidate"):
            with Runtime(self.root / "ab" / f"{role}.db", existing_only=True) as runtime:
                for row in report["cases"]:
                    state = runtime.replay("s04", row["id"], use_checkpoint=False)
                    self.assertEqual(state["inputs"], dict(value=row["input"], seed=row["seed"]))
                    self.assertEqual(row[role]["input_sha256"], state["input_hash"])
                    self.assertEqual(row[role]["usage_units"], 1)
        failed = next(row for row in report["cases"] if row["id"] == "zero")
        self.assertEqual(failed["candidate"]["error"], {"type": "ZeroDivisionError"})
        self.assertEqual(failed["candidate"]["status"], "execution_failure")

    def test_identity_and_reproducibility(self):
        a = self.compare("a")
        changed = copy.deepcopy(FIXTURE)
        changed["cases"].reverse()
        self.assertEqual(a, self.compare("b", changed))
        self.assertEqual(a["fixture_sha256"], digest(dict(schema_version=1,
                         cases=sorted(FIXTURE["cases"], key=lambda row: row["id"]))))
        changed["cases"][0]["expected"] += 1
        self.assertNotEqual(a["fixture_sha256"], self.compare("c", changed)["fixture_sha256"])
        versions = [a["roles"][r]["version_id"] for r in ("baseline", "candidate")]
        self.assertNotEqual(*versions)
        for version in versions:
            self.assertRegex(version, r"^sha256:[0-9a-f]{64}$")
        same = self.compare("d", candidate="forward")
        self.assertEqual(same["roles"]["candidate"]["version_id"], versions[0])
        self.assertEqual(same["delta_correct"], 0)
        with self.assertRaises(FileExistsError):
            self.compare("a")

    def test_invalid_fixture_or_policy_creates_no_state(self):
        with self.assertRaises(ValidationError):
            self.compare("bad", dict(schema_version=1, cases=[]))
        with self.assertRaises(ValidationError):
            self.compare("bad", candidate="unknown")
        self.assertFalse((self.root / "bad").exists())

    def test_process_demo_and_fresh_process_replay(self):
        directory = self.root / "e2e"
        output = subprocess.check_output([sys.executable, "-m", "examples.runtime_evaluation",
                                          "--work-dir", str(directory), "--seed", "17"])
        report = json.loads(output)
        raw = subprocess.check_output([sys.executable, "-m", "agentfabric", "replay", "--full",
                                      "--db", str(directory / "candidate.db"), "--namespace",
                                      "s04", "--run-id", "zero"])
        self.assertEqual(json.loads(raw)["state"]["status"], "failed")
        self.assertEqual(report["roles"]["candidate"]["counts"]["execution_failure"], 1)
