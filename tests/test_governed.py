import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import agentfabric as af
from tests.test_runtime import workflow


class GovernedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "runtime.db"
        self.calls = []
        self.rule = dict(principal="team", tool="echo", version="1", effect="allow")

    def bindings(self, rules, kind="pure", handler=None):
        cap = af.LocalCapabilities(rules)
        def local(args):
            self.calls.append(args)
            return args["index"]
        cap.register("echo", "1", kind, {"index": "integer"}, handler or local)
        return cap

    def submit(self, runtime, args=None, kind="pure", count=1):
        definition = workflow(kind, count)
        definition["schema_version"] = 2
        if args is not None:
            definition["steps"][0]["args"] = args
        runtime.submit("team", "r", definition, {"private": "unrelated"})

    def test_scoped_dispatch_budget_cancel_replay(self):
        caps = self.bindings([self.rule])
        with af.Runtime(self.db, capabilities=caps) as rt:
            self.submit(rt, count=2)
            first = rt.run("team", "r", max_steps=1)
            self.assertEqual(first["steps"]["s0"]["result"], 0)
            self.assertEqual(rt.replay("team", "r", use_checkpoint=False), first)
            rt.cancel("team", "r")
            self.assertEqual(rt.run("team", "r")["status"], "cancelled")
        self.assertEqual(self.calls, [{"index": 0}])

    def test_denials_precede_intent(self):
        for rules, args in [
            ([], {}), ([dict(self.rule, effect="deny")], {}),
            *[([dict(self.rule, **{field: "other"})], {"index": 1})
              for field in ("principal", "tool", "version")],
            ([self.rule], {"index": True}), ([self.rule], {"index": 1, "extra": "secret"}),
            ([self.rule], {}), ([self.rule], {"index": "x" * 4096}),
        ]:
            with self.subTest(rules=rules, args=list(args)), tempfile.TemporaryDirectory() as tmp:
                with af.Runtime(Path(tmp)/"r.db", capabilities=self.bindings(rules)) as rt:
                    self.submit(rt, args)
                    state = rt.run("team", "r")
                    self.assertEqual(state["status"], "failed")
                    self.assertEqual(state["steps"]["s0"]["attempt"], 0)
                    self.assertEqual(rt.events("team", "r")[-1]["kind"], "CapabilityRejected")
                    self.assertNotIn("secret", str(rt.events("team", "r")[-1]))
        self.assertEqual(self.calls, [])

    def test_conflict_and_malformed_config(self):
        for rules in ([self.rule, dict(self.rule, effect="deny")], [dict(self.rule, extra=1)]):
            with self.assertRaises(af.ValidationError):
                self.bindings(rules)

    def test_restart_without_policy_denies_even_with_legacy_handler(self):
        with af.Runtime(self.db, capabilities=self.bindings([self.rule])) as rt:
            self.submit(rt)
        registry = af.ToolRegistry()
        registry.register("echo", "1", "pure", self.calls.append)
        with af.Runtime(self.db, registry) as rt:
            self.assertEqual(rt.run("team", "r")["status"], "failed")
        self.assertEqual(self.calls, [])

    def test_interrupted_effect_recovery_precedes_policy(self):
        def stop(args):
            self.calls.append(args)
            raise SystemExit()
        with af.Runtime(self.db, capabilities=self.bindings([self.rule], "effect", stop)) as rt:
            self.submit(rt, kind="effect")
            with self.assertRaises(SystemExit):
                rt.run("team", "r")
        with af.Runtime(self.db) as rt:
            self.assertEqual(rt.replay("team", "r")["steps"]["s0"]["status"], "running")
            self.assertEqual(rt.run("team", "r")["status"], "uncertain")
        self.assertEqual(len(self.calls), 1)

    def test_exact_byte_limit_and_offline_replay(self):
        caps = af.LocalCapabilities([self.rule])
        calls = []
        def measure(args):
            calls.append(len(args["s"]))
            return calls[-1]
        caps.register("echo", "1", "pure", {"s": "string"}, measure)
        for size, expected in [(4088, "succeeded"), (4089, "failed")]:
            with self.subTest(size=size), tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "limit.db"
                with af.Runtime(db, capabilities=caps) as rt:
                    self.submit(rt, {"s": "a" * size})
                    state = rt.run("team", "r")
                    self.assertEqual(state["status"], expected)
                    rt.checkpoint("team", "r")
                result = subprocess.run(
                    [sys.executable, "-m", "agentfabric", "replay", "--full", "--db", str(db),
                     "--namespace", "team", "--run-id", "r"], check=True, capture_output=True,
                )
                self.assertEqual(json.loads(result.stdout)["state"], state)
        self.assertEqual(calls, [4088])
