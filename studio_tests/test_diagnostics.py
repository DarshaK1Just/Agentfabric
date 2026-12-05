"""Diagnostic timing is opt-in and never records SQL or request payloads."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agentfabric.studio import diagnostics


class DiagnosticTests(unittest.TestCase):
    def test_request_stage_uses_both_clocks_and_only_named_durations(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "timing.jsonl"
            with mock.patch.object(diagnostics, "_PATH", str(path)):
                started = diagnostics.begin("afbench-ingest-7")
                mark = time.monotonic_ns()
                diagnostics.record("pool_checkout_ping", mark)
                diagnostics.end(started, 200)
            row = json.loads(path.read_text())
            self.assertEqual(row["request_id"], "afbench-ingest-7")
            self.assertEqual(row["status"], 200)
            self.assertGreater(row["started_unix_ns"], 1_000_000_000_000_000_000)
            self.assertLess(row["started_monotonic_ns"], row["ended_monotonic_ns"])
            self.assertEqual(row["stages"]["pool_checkout_ping"]["count"], 1)
            self.assertNotIn("sql", path.read_text())

    def test_disabled_probe_writes_nothing(self):
        with mock.patch.object(diagnostics, "_PATH", ""):
            self.assertIsNone(diagnostics.begin("afbench-ingest-8"))
            self.assertFalse(diagnostics.active())
