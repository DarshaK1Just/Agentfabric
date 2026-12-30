"""Behavioral checks for the checkout CLI and developer entry points."""

import json
import contextlib
import io
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock

from agentfabric import Runtime, ToolRegistry
import agentfabric.__main__ as cli_module


ROOT = Path(__file__).resolve().parents[1]


def definition():
    return {"schema_version": 1, "name": "cli", "version": "1", "steps": [
        {"id": "one", "tool": "echo", "version": "1", "kind": "pure"},
        {"id": "two", "tool": "echo", "version": "1", "kind": "pure"},
    ]}


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "runtime.db"
        registry = ToolRegistry()
        registry.register("echo", "1", "pure", lambda ctx: {"value": ctx.inputs["value"]})
        with Runtime(self.path, registry) as runtime:
            runtime.submit("test", "run", definition(), {"value": 7})
            runtime.run("test", "run")

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, command, *extra, path=None):
        return subprocess.run(
            [sys.executable, "-m", "agentfabric", command, "--db", str(path or self.path),
             "--namespace", "test", "--run-id", "run", *extra],
            cwd=ROOT, capture_output=True, text=True, timeout=15,
        )

    def test_inspect_returns_verified_state_without_changing_database(self):
        before = self.path.read_bytes()
        result = self.cli("inspect")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(result.stdout)
        self.assertEqual(state["status"], "succeeded")
        self.assertEqual(state["steps"]["two"]["result"], {"value": 7})
        self.assertEqual(self.path.read_bytes(), before)

    def test_replay_and_events_work_without_any_registered_adapters(self):
        before = self.path.read_bytes()
        replay = self.cli("replay", "--full")
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout)["mode"], "full")
        self.assertEqual(json.loads(replay.stdout)["state"]["status"], "succeeded")
        events = self.cli("events")
        self.assertEqual(events.returncode, 0, events.stderr)
        kinds = [event["kind"] for event in json.loads(events.stdout)]
        self.assertEqual(kinds, ["RunAdmitted", "PureStarted", "StepSucceeded",
                                 "PureStarted", "StepSucceeded"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_checkpoint_at_historical_sequence_is_validated_on_replay(self):
        checkpoint = self.cli("checkpoint", "--at-seq", "3")
        self.assertEqual(checkpoint.returncode, 0, checkpoint.stderr)
        self.assertEqual(json.loads(checkpoint.stdout)["seq"], 3)
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE namespace='test' AND run_id='run' AND seq=3"
            ).fetchone()[0], 1)
        replay = self.cli("replay")
        self.assertEqual(replay.returncode, 0, replay.stderr)
        payload = json.loads(replay.stdout)
        self.assertEqual(payload["mode"], "checkpoint_validated")
        self.assertEqual(payload["state"]["steps"]["two"]["result"], {"value": 7})
        with sqlite3.connect(self.path) as connection:
            connection.execute("UPDATE checkpoints SET prefix_hash='forged'")
        corrupted = self.cli("replay")
        self.assertNotEqual(corrupted.returncode, 0)
        self.assertIn("IntegrityError", corrupted.stderr)

    def test_all_commands_refuse_missing_database_without_creating_it(self):
        missing = Path(self.tmp.name) / "missing.db"
        for command in ("inspect", "replay", "events", "checkpoint"):
            with self.subTest(command=command):
                result = self.cli(command, path=missing)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("DatabaseNotFound", result.stderr)
                self.assertFalse(missing.exists())

    def test_empty_file_is_not_initialized(self):
        empty = Path(self.tmp.name) / "empty.db"
        empty.touch()
        result = self.cli("inspect", path=empty)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("IntegrityError", result.stderr)
        self.assertEqual(empty.read_bytes(), b"")

    def test_inspection_rename_race_never_recreates_database(self):
        moved = self.path.with_suffix(".moved")
        validated = threading.Event()
        continue_open = threading.Event()
        original = cli_module._existing_database

        def pause_after_header(value):
            result = original(value)
            validated.set()
            if not continue_open.wait(3):
                raise TimeoutError("test synchronization deadline")
            return result

        def rename_after_validation():
            if validated.wait(3):
                self.path.rename(moved)
                continue_open.set()

        worker = threading.Thread(target=rename_after_validation)
        worker.start()
        try:
            with unittest.mock.patch.object(cli_module, "_existing_database", side_effect=pause_after_header):
                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    returncode = cli_module.main([
                        "inspect", "--db", str(self.path),
                        "--namespace", "test", "--run-id", "run",
                    ])
        finally:
            continue_open.set()
            worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertNotEqual(returncode, 0)
        self.assertFalse(self.path.exists())
        self.assertTrue(moved.exists())

    def test_foreign_empty_sqlite_database_is_not_initialized(self):
        foreign = Path(self.tmp.name) / "foreign.db"
        with sqlite3.connect(foreign) as connection:
            connection.execute("VACUUM")
        before = foreign.read_bytes()
        result = self.cli("inspect", path=foreign)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("IntegrityError", result.stderr)
        self.assertEqual(foreign.read_bytes(), before)

    def test_corrupt_projection_fails_without_printing_unverified_state(self):
        with sqlite3.connect(self.path) as connection:
            connection.execute("UPDATE runs SET state_json='{}'")
        result = self.cli("inspect")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("IntegrityError", result.stderr)

    def test_held_owner_prevents_cli_access(self):
        with Runtime(self.path):
            result = self.cli("inspect")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("RuntimeBusy", result.stderr)

    def test_unknown_command_cannot_load_python_adapter(self):
        result = self.cli("run", "--adapter", "os.system")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")


class DeveloperEntrypointTests(unittest.TestCase):
    def test_demo_reconciles_real_sigkill_from_independent_receipt(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "demo"
            result = subprocess.run(
                [sys.executable, "-m", "examples.durable_demo", "--work-dir", str(output)],
                cwd=ROOT, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["deterministic"]["result"], {"answer": 17})
            self.assertEqual(report["crash"]["worker_returncode"], -9)
            self.assertEqual(report["crash"]["recovered_status"], "uncertain")
            self.assertEqual(report["crash"]["final_status"], "succeeded")
            self.assertEqual(report["crash"]["effect_count"], 1)
            self.assertEqual(report["crash"]["provider_calls"], 1)
            self.assertEqual(report["replay_adapter_calls"], 0)
            with sqlite3.connect(output / "provider.db") as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM effects").fetchone()[0], 1)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 1)
            with Runtime(output / "crash.db") as runtime:
                events = runtime.events("demo", "crashed")
            self.assertEqual([event["kind"] for event in events], [
                "RunAdmitted", "EffectIntent", "EffectUncertain", "EffectResolved",
                "PureStarted", "StepSucceeded",
            ])

    def test_benchmark_keeps_raw_samples_and_reports_limits(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "benchmark"
            result = subprocess.run(
                [sys.executable, "-m", "benchmarks.local_runtime", "--output", str(output),
                 "--repetitions", "2", "--runs", "3", "--warmup", "1", "--seed", "17"],
                cwd=ROOT, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            raw = json.loads((output / "raw_timings.json").read_text())
            summary = json.loads((output / "summary.json").read_text())
            self.assertEqual(len(raw["samples"]), 6)
            self.assertEqual(summary["sample_count"], 6)
            self.assertEqual(summary["outcomes"], {
                "succeeded": 6, "failed": 0, "uncertain": 0, "unfinished": 0,
            })
            self.assertEqual(summary["metadata"]["parameters"]["seed"], 17)
            self.assertEqual(summary["metadata"]["durability"]["journal_mode"], "delete")
            self.assertEqual(summary["metadata"]["durability"]["synchronous"], "EXTRA")
            for key in ("git", "python", "sqlite", "os", "cpu", "ram_bytes"):
                self.assertIn(key, summary["metadata"])
            self.assertIn("storage", summary["metadata"])
            self.assertEqual(summary["metadata"]["storage"]["output_path"], str(output.resolve()))
            self.assertIn("mount", summary["metadata"]["storage"])
            self.assertIn("quota_status", summary["metadata"]["cpu"])
            self.assertIn("affinity_logical_count", summary["metadata"]["cpu"])
            for sample in raw["samples"]:
                self.assertEqual(sample["status"], "succeeded")
                for phase in ("admission_ns", "execution_ns", "admission_execution_ns",
                              "full_replay_ns", "checkpoint_validated_replay_ns"):
                    self.assertGreaterEqual(sample[phase], 0)
            self.assertIsNone(summary["timings"]["admission_execution_ns"]["p99_ci_95_ns"][1])
            self.assertIn("independence", summary["percentile_limits"])

    def test_benchmark_rejects_nonpositive_sample_counts_without_creating_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "benchmark"
            result = subprocess.run(
                [sys.executable, "-m", "benchmarks.local_runtime", "--output", str(output),
                 "--runs", "0"], cwd=ROOT, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 2)
            self.assertFalse(output.exists())

    def test_benchmark_refuses_to_overwrite_previous_measurements(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            previous = output / "raw_timings.json"
            previous.write_text('{"previous":true}\n')
            result = subprocess.run(
                [sys.executable, "-m", "benchmarks.local_runtime", "--output", str(output),
                 "--runs", "1", "--repetitions", "1", "--warmup", "0"],
                cwd=ROOT, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn('"error": "FileExistsError"', result.stderr)
            self.assertEqual(previous.read_text(), '{"previous":true}\n')
            self.assertFalse((output / "summary.json").exists())


if __name__ == "__main__":
    unittest.main()
