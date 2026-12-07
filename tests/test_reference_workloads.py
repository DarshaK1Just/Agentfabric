from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from examples.reference_workloads import (
    CASES, WORKLOADS, InvalidEvidence, ReviewRequired, attribute, decide, demonstrate, reconcile,
)


class ReferenceWorkloadTests(unittest.TestCase):
    def test_durable_cases(self):
        with tempfile.TemporaryDirectory() as path:
            report = demonstrate(Path(path))
            self.assertEqual(len(report), 6)
            self.assertEqual(sum(item["status"] == "failed" for item in report.values()), 3)
            with self.assertRaises(FileExistsError):
                demonstrate(Path(path))

    def test_malformed_and_conflicting_records(self):
        for name, handler in WORKLOADS.items():
            row = CASES[name][0][0][0]
            conflict = list(row)
            conflict[-1] = {"triage": "fail", "attribute": "log", "reconcile": 0}[name]
            for payload in ({}, {"rows": []}, {"rows": [row] * 65}, {"rows": [row, conflict]},
                            {"rows": [["x" * 33, *row[1:]]]}, {"rows": [row + [0]]},
                            {"rows": [[*row[:-1], {}]]}):
                with self.subTest(name=name, payload=payload), self.assertRaises(InvalidEvidence):
                    handler(SimpleNamespace(inputs=payload))

    def test_minor_units_and_missing_side(self):
        for amount in (True, 1.25, 10**9 + 1, -(10**9 + 1)):
            with self.assertRaises(InvalidEvidence):
                reconcile(SimpleNamespace(inputs={"rows": [["txn", "cash", "book", amount]]}))
        report = reconcile(SimpleNamespace(inputs={"rows": [["txn", "cash", "book", 0]]}))
        self.assertEqual(report, {"differences": {"cash": {"delta": 0, "missing": ["statement"]}}})

    def test_ambiguous_attribution(self):
        rows = [["a", "cart", "log"], ["b", "cart", "metric"],
                ["c", "auth", "metric"], ["d", "auth", "log"]]
        report = attribute(SimpleNamespace(inputs={"rows": rows}))
        self.assertEqual(report, {"corroborated": ["auth", "cart"]})
        with self.assertRaises(ReviewRequired):
            decide(SimpleNamespace(outputs={"assess": report}))
