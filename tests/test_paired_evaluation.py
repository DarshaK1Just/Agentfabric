import json
import subprocess
import sys
import unittest

from agentfabric.errors import ValidationError
from agentfabric.paired_evaluation import evaluate


def case(name, value, split="heldout"):
    return {"id": name, "split": split, "input": [value], "expected": value}


def fixture():
    return {"schema_version": 1, "cases": [
        case("dev", 9, "development"), case("b", 2), case("a", 1),
    ]}


def first(values, seed):
    return values.pop()


def run(data, seed=17):
    return evaluate(data, first, lambda values, seed: False, seed=seed)


class PairedTests(unittest.TestCase):
    def test_raw_evidence_negative_candidate_and_private_inputs(self):
        data = fixture()
        def negative(values, seed):
            self.assertEqual(len(values), 1)
            return False
        report = evaluate(data, first, negative, seed=17)
        self.assertEqual(data, fixture())
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["summary"], {"pairs": 2, "baseline_correct": 2,
                                             "candidate_correct": 0, "delta_correct": -2})
        for row in report["cases"]:
            self.assertEqual(row["input"], [row["expected"]])
            self.assertEqual(row["baseline"], {"outcome": row["expected"], "correct": True})
            self.assertEqual(row["candidate"], {"outcome": False, "correct": False})

    def test_order_and_seed(self):
        data = fixture()
        original = run(data)
        data["cases"].reverse()
        self.assertEqual(original, run(data))
        self.assertEqual([r["id"] for r in original["cases"]], ["a", "b"])
        self.assertNotEqual(original["cases"][0]["seed"], run(data, 18)["cases"][0]["seed"])
        def echo_seed(values, seed):
            return seed
        for row in evaluate(data, echo_seed, echo_seed, seed=17)["cases"]:
            self.assertEqual(row["baseline"]["outcome"], row["seed"])
            self.assertEqual(row["candidate"], row["baseline"])

    def test_invalid_cases_fail_before_execution(self):
        for cases in ([], [case("d", 0, "development")], [case("a", 1), case("a", 2)],
                      [case("a", 1), case("alias", 1, "development")],
                      [case("a", 1, "unknown")], [{"id": "a", "input": [], "split": "heldout"}],
                      [42], [case("", 1)]):
            with self.subTest(cases=cases), self.assertRaises(ValidationError):
                evaluate({"schema_version": 1, "cases": cases}, self.fail, self.fail, seed=0)

    def test_version_and_missing_policy_outcome(self):
        data = fixture()
        with self.assertRaises(ValidationError):
            evaluate(data, first, lambda values, seed: None, seed=0)
        data["schema_version"] = True
        with self.assertRaises(ValidationError):
            run(data)

    def test_demo_entry_point(self):
        command = [sys.executable, "-m", "examples.paired_evaluation", "--seed", "17"]
        output = subprocess.check_output(command)
        self.assertEqual(output, subprocess.check_output(command))
        self.assertLess(json.loads(output)["summary"]["delta_correct"], 0)
