import tempfile
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

from agentfabric import Runtime, ToolRegistry
from agentfabric.errors import InvalidTransition, RuntimeBusy, ToolUnavailable, ValidationError


def workflow(kind="pure", count=1):
    return {"schema_version": 1, "name": "runtime", "version": "1", "steps": [
        {"id": f"s{i}", "tool": "echo", "version": "1", "kind": kind, "args": {"index": i}}
        for i in range(count)
    ]}


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "runtime.db"
        self.calls = []
        self.registry = ToolRegistry()

    def tearDown(self):
        self.tmp.cleanup()

    def handler(self, context):
        self.calls.append(context.step_id)
        return {"index": context.args["index"], "prior": sorted(context.outputs)}

    def test_sequential_outputs_and_terminal_idempotence(self):
        self.registry.register("echo", "1", "pure", self.handler)
        with Runtime(self.path, self.registry) as runtime:
            runtime.submit("test", "r1", workflow(count=2), {"value": 7})
            first = runtime.run("test", "r1", max_steps=1)
            self.assertEqual(first["steps"]["s0"]["result"], {"index": 0, "prior": []})
            self.assertEqual(first["status"], "running")
            final = runtime.run("test", "r1")
            self.assertEqual(final["steps"]["s1"]["result"], {"index": 1, "prior": ["s0"]})
            self.assertEqual(final["status"], "succeeded")
            self.assertEqual(runtime.run("test", "r1"), final)
            self.assertEqual(runtime.cancel("test", "r1"), final)
        self.assertEqual(self.calls, ["s0", "s1"])

    def test_pure_exception_is_failed_and_not_retried(self):
        def broken(_):
            raise ValueError("SECRET_NOT_TO_PERSIST")
        self.registry.register("echo", "1", "pure", broken)
        with Runtime(self.path, self.registry) as runtime:
            runtime.submit("test", "r1", workflow(), {})
            state = runtime.run("test", "r1")
            self.assertEqual(state["status"], "failed")
            self.assertEqual(state["steps"]["s0"]["error"], {"type": "ValueError"})
            self.assertNotIn("SECRET_NOT_TO_PERSIST", str(runtime.events("test", "r1")))
            self.assertEqual(runtime.run("test", "r1"), state)

    def test_pure_nonjson_output_is_failed(self):
        self.registry.register("echo", "1", "pure", lambda _: object())
        with Runtime(self.path, self.registry) as runtime:
            runtime.submit("test", "r1", workflow(), {})
            self.assertEqual(runtime.run("test", "r1")["status"], "failed")

    def test_registered_tool_kind_must_match_committed_definition(self):
        self.registry.register("echo", "1", "effect", self.handler)
        with Runtime(self.path, self.registry) as runtime:
            runtime.submit("test", "r1", workflow(), {})
            with self.assertRaises(ToolUnavailable):
                runtime.run("test", "r1")
            self.assertEqual(runtime.replay("test", "r1")["seq"], 1)
        self.assertEqual(self.calls, [])

    def test_duplicate_registry_binding_is_not_silently_replaced(self):
        self.registry.register("echo", "1", "pure", self.handler)
        with self.assertRaises(ValidationError):
            self.registry.register("echo", "1", "pure", lambda _: "changed")

    def test_missing_tool_version_preserves_pending_run(self):
        self.registry.register("echo", "2", "pure", self.handler)
        with Runtime(self.path, self.registry) as runtime:
            runtime.submit("test", "r1", workflow(), {})
            with self.assertRaises(ToolUnavailable):
                runtime.run("test", "r1")
            self.assertEqual(runtime.replay("test", "r1")["status"], "pending")

    def test_cancel_before_dispatch_is_terminal(self):
        self.registry.register("echo", "1", "pure", self.handler)
        with Runtime(self.path, self.registry) as runtime:
            runtime.submit("test", "r1", workflow(), {})
            cancelled = runtime.cancel("test", "r1")
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertEqual(runtime.run("test", "r1"), cancelled)
            self.assertEqual(runtime.cancel("test", "r1"), cancelled)
        self.assertEqual(self.calls, [])

    def test_interrupted_pure_step_restarts_safely(self):
        self.registry.register("echo", "1", "pure", self.handler)
        with Runtime(self.path, self.registry) as runtime:
            state = runtime.submit("test", "r1", workflow(), {})
            runtime._store.append("test", "r1", state["seq"], "PureStarted", {"step_id": "s0"})
        with Runtime(self.path, self.registry) as runtime:
            state = runtime.run("test", "r1")
            self.assertEqual(state["status"], "succeeded")
            self.assertEqual(state["steps"]["s0"]["attempt"], 2)
        self.assertEqual(self.calls, ["s0"])

    def test_invalid_max_steps_does_not_dispatch(self):
        self.registry.register("echo", "1", "pure", self.handler)
        with Runtime(self.path, self.registry) as runtime:
            runtime.submit("test", "r1", workflow(), {})
            for value in [True, 0, -1, 1.5]:
                with self.subTest(value=value), self.assertRaises(ValidationError):
                    runtime.run("test", "r1", max_steps=value)
            self.assertEqual(runtime.replay("test", "r1")["seq"], 1)
        self.assertEqual(self.calls, [])

    def test_closed_runtime_rejects_commands_and_double_close_is_safe(self):
        runtime = Runtime(self.path)
        runtime.close()
        runtime.close()
        with self.assertRaises(RuntimeBusy):
            runtime.submit("test", "r1", workflow(), {})

    def test_effect_dispatch_has_committed_intent_without_open_transaction(self):
        observations = []
        with Runtime(self.path, self.registry) as runtime:
            def effect(context):
                observations.append(runtime._store.connection.in_transaction)
                row = runtime._store.connection.execute("SELECT kind FROM events ORDER BY seq DESC LIMIT 1").fetchone()
                self.assertEqual(row[0], "EffectIntent")
                self.assertIsInstance(context.effect_key, str)
                return "ok"
            self.registry.register("echo", "1", "effect", effect)
            runtime.submit("test", "r1", workflow("effect"), {})
            self.assertEqual(runtime.run("test", "r1")["status"], "succeeded")
        self.assertEqual(observations, [False])

    def test_database_contention_is_bounded_and_cannot_dispatch_without_intent(self):
        self.registry.register("echo", "1", "effect", self.handler)
        with Runtime(self.path, self.registry) as runtime:
            runtime.submit("test", "r1", workflow("effect"), {})
            # A raw connection models database contention/failure; real clients
            # must honor Runtime ownership. The failed write must not call a tool.
            blocker = sqlite3.connect(self.path, isolation_level=None)
            try:
                blocker.execute("BEGIN IMMEDIATE")
                with self.assertRaises(sqlite3.OperationalError):
                    runtime.run("test", "r1")
                self.assertEqual(self.calls, [])
            finally:
                blocker.rollback()
                blocker.close()
            self.assertEqual(runtime.replay("test", "r1")["seq"], 1)
            self.assertEqual(runtime.run("test", "r1")["status"], "succeeded")
        self.assertEqual(self.calls, ["s0"])

    def test_contention_worker_has_parent_enforced_deadline_and_stall_control(self):
        self.registry.register("echo", "1", "effect", self.handler)
        with Runtime(self.path, self.registry) as runtime:
            runtime.submit("test", "r1", workflow("effect"), {})
        blocker = sqlite3.connect(self.path, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")
        worker = (
            "import json, sys\n"
            "from agentfabric import Runtime, ToolRegistry\n"
            "r=ToolRegistry(); r.register('echo','1','effect',lambda _: {'ok': True})\n"
            "try:\n"
            "    Runtime(sys.argv[1], r).run('test','r1')\n"
            "except BaseException as e:\n"
            "    print(json.dumps({'type': type(e).__name__}))\n"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", worker, str(self.path)],
            cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            stdout, stderr = process.communicate(timeout=3)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertIn('"type": "OperationalError"', stdout)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=3)
            blocker.rollback()
            blocker.close()


if __name__ == "__main__":
    unittest.main()
