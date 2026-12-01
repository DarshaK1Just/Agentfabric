import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from agentfabric import LocalCapabilities, Runtime
from tests.test_runtime import workflow


class TrustedStdioTests(unittest.TestCase):
    def exercise(self, mode, *, effect=False, allowed=True, invalid=False):
        with tempfile.TemporaryDirectory() as folder:
            db, log = Path(folder)/"db", Path(folder)/"peer.log"
            rules = [{"principal": "ns", "tool": "echo", "version": "1", "effect": "allow"}]
            caps = LocalCapabilities(rules if allowed else [])
            self.assertTrue(hasattr(caps, "register_stdio"), "missing trusted stdio binding")
            kind = "effect" if effect else "pure"
            caps.register_stdio("echo", "1", kind, {"index": "integer"},
                                argv=(sys.executable, "-I", str(Path(__file__).with_name("mcp_peer.py").resolve()),
                                      mode, str(log)), peer_tool="fixed", timeout=1)
            definition = workflow(kind)
            definition["schema_version"] = 2
            if invalid:
                definition["steps"][0]["args"] = {"index": False}
            with Runtime(db, capabilities=caps) as rt:
                rt.submit("ns", "r", definition, {})
                state = rt.run("ns", "r")
                events = rt.events("ns", "r")
            if mode == "helper":
                self.assertEqual(state["status"], "succeeded")
                with open(str(log) + ".lock") as lock:
                    deadline = time.monotonic() + 0.5
                    while True:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            if time.monotonic() >= deadline:
                                self.fail("Same-group helper still holds the fixture lock")
                            time.sleep(0.005)
            before = log.read_bytes() if log.exists() else b""
            with Runtime(db, capabilities=caps) as rt:
                self.assertEqual(rt.replay("ns", "r"), state)
                self.assertEqual(rt.run("ns", "r"), state)
            self.assertEqual(log.read_bytes() if log.exists() else b"", before)
            records = [json.loads(line) for line in before.splitlines()]
            if records:
                with self.assertRaises(ProcessLookupError):
                    os.kill(records[0], 0)
            return state, events, records

    def test_success_releases_same_group_helper_resources(self):
        self.exercise("helper")

    def test_protocol_success(self):
        state, _, records = self.exercise("ok")
        self.assertEqual(state["steps"]["s0"]["result"], {"content": [{"type": "text", "text": "ok"}]})
        self.assertEqual(records[1:], [{"name": "fixed", "arguments": {"index": 0}}])

    def test_preflight_prevents_process_launch(self):
        for options in ({"allowed": False}, {"invalid": True}):
            state, _, records = self.exercise("ok", **options)
            self.assertEqual(state["steps"]["s0"]["attempt"], 0)
            self.assertEqual(records, [])

    def test_protocol_failures_redacted_and_reaped(self):
        for mode in ("version", "malformed", "id", "bad-content", "error", "stdout", "stderr", "timeout"):
            with self.subTest(mode=mode):
                state, events, records = self.exercise(mode)
                self.assertEqual(state["status"], "failed")
                self.assertEqual(state["steps"]["s0"]["error"], {"type": "AdapterError"})
                self.assertNotIn("private-diagnostic", str(events))
                self.assertEqual(len(records), 1 if mode == "version" else 2)

    def test_interrupted_peer_effect_is_uncertain(self):
        state, events, records = self.exercise("interrupt", effect=True)
        self.assertEqual(state["status"], "uncertain")
        intent = next(e for e in events if e["kind"] == "EffectIntent")
        self.assertEqual(records[1:], [{"name": "fixed", "arguments": {"index": 0},
                                      "_meta": {"agentfabric.local/effectKey": intent["payload"]["effect_key"]}}])
