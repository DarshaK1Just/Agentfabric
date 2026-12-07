import argparse
import json
from pathlib import Path
import tempfile
import time
import unittest

from benchmarks.s06 import main, summarize, supervise, workload


class LocalHarness(unittest.TestCase):
    def test_invalid_bounds(self):
        for flags in (["--runs", "-1"], ["--shards", "9"], ["--timeout", "0"],
                      ["--capacity", "5", "--burst", "4"]):
            with self.assertRaises(SystemExit):
                main(["--output", ".", *flags])

    def test_timeout_reaps_child(self):
        result = supervise([(time.sleep, (30,))], .1)
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["exits"], [-9])

    def test_missing_duplicate_and_partial(self):
        with tempfile.TemporaryDirectory() as path:
            args = argparse.Namespace(output=Path(path), shards=1, runs=0, seed=1, burst=2, capacity=1)
            self.assertIsNone(summarize(args, 1)["p95_ns"])
            args.runs = 2
            key, value = workload(0, 2, 1)[0]
            line = json.dumps(dict(id=key, value=value, status="succeeded", latency_ns=10))
            (args.output / "0.jsonl").write_text(line + "\n" + line + "\n{")
            result = summarize(args, 1)
            self.assertFalse(result["reconciled"])
            self.assertEqual((result["missing"], len(result["errors"])), (1, 2))

    def test_process_crash_and_recovery(self):
        with tempfile.TemporaryDirectory() as path:
            output = Path(path) / "run"
            self.assertEqual(main(["--output", str(output), "--runs", "3"]), 0)
            def read(name):
                return json.loads((output / name).read_text())
            self.assertEqual(read("kill.json")["exitcode"], -9)
            self.assertEqual(read("uncertain.json")["status"], "uncertain")
            self.assertEqual(read("recovery.json"), dict(calls=1, effects=1, status="succeeded"))
            self.assertEqual((read("stress.json")["succeeded"], read("stress.json")["rejected"]), (4, 2))
