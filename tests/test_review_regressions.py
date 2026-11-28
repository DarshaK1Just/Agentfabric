"""Regressions for defects reproduced by independent source review."""

import tempfile
import os
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agentfabric import Runtime, ToolRegistry, ValidationError
from agentfabric.codec import clone
import agentfabric.storage as storage


class IndependentReviewRegressions(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, "fork"), "POSIX fork required")
    def test_idle_fork_child_cannot_keep_owner_lock_after_parent_close(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "runtime.db"
            runtime = Runtime(path)
            ready_read, ready_write = os.pipe()
            exit_read, exit_write = os.pipe()
            child = os.fork()
            if child == 0:
                os.close(ready_read)
                os.close(exit_write)
                os.write(ready_write, b"ready")
                os.close(ready_write)
                # Deliberately never close the inherited Runtime in this child.
                os.read(exit_read, 1)
                os._exit(0)
            os.close(ready_write)
            os.close(exit_read)
            try:
                self.assertEqual(os.read(ready_read, 5), b"ready")
                runtime.close()
                # The child is still alive, but ownership belongs only to parent.
                os.kill(child, 0)
                with Runtime(path):
                    pass
            finally:
                runtime.close()
                os.close(ready_read)
                os.close(exit_write)
                os.waitpid(child, 0)

    def test_surrogate_codepoints_cannot_silently_alias_scalar_json_keys(self):
        scalar = "\U0001f600"
        surrogate_pair = "\ud83d\ude00"
        self.assertNotEqual(scalar, surrogate_pair)
        # Python strings differ, but ensure_ascii JSON emits the same escape
        # sequence for both. Accepting both keys would silently discard one.
        for value in (surrogate_pair, "\ud800", {surrogate_pair: "value"},
                      {scalar: "first", surrogate_pair: "second"}):
            with self.subTest(value_type=type(value).__name__), self.assertRaises(ValidationError):
                clone(value)
        self.assertEqual(clone({scalar: "preserved"}), {scalar: "preserved"})

    def test_reconciliation_detaches_result_and_evidence_before_transaction(self):
        with tempfile.TemporaryDirectory() as temporary:
            registry = ToolRegistry()

            def unknown(_):
                raise RuntimeError("unknown external outcome")

            registry.register("effect", "1", "effect", unknown)
            definition = {"schema_version": 1, "name": "review", "version": "1", "steps": [
                {"id": "step", "tool": "effect", "version": "1", "kind": "effect"},
            ]}
            with Runtime(Path(temporary) / "runtime.db", registry) as runtime:
                runtime.submit("test", "run", definition, {})
                state = runtime.run("test", "run")
                key = state["steps"]["step"]["effect_key"]
                result = {"receipt": {"value": "confirmed"}}
                evidence = {"source": "provider", "reference": "confirmed-receipt"}
                reduced, mutated = threading.Event(), threading.Event()

                def mutate_caller_values():
                    if reduced.wait(timeout=5):
                        result["receipt"]["value"] = "caller-mutation"
                        evidence["reference"] = "caller-mutation"
                        mutated.set()

                original = storage.reduce_event

                def after_reduction(previous, kind, payload, sequence):
                    next_state = original(previous, kind, payload, sequence)
                    if kind == "EffectResolved":
                        reduced.set()
                        if not mutated.wait(timeout=5):
                            raise AssertionError("Mutation handshake did not complete")
                    return next_state

                thread = threading.Thread(target=mutate_caller_values)
                thread.start()
                try:
                    with patch.object(storage, "reduce_event", side_effect=after_reduction):
                        resolved = runtime.resolve_effect(
                            "test", "run", "step", key, outcome="succeeded", result=result, evidence=evidence,
                        )
                finally:
                    reduced.set()
                    thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(resolved["steps"]["step"]["result"], {"receipt": {"value": "confirmed"}})
                self.assertEqual(runtime.replay("test", "run"), resolved)
                resolution = runtime.events("test", "run")[-1]["payload"]
                self.assertEqual(resolution["evidence"]["reference"], "confirmed-receipt")
                self.assertEqual(resolution["result"], {"receipt": {"value": "confirmed"}})


if __name__ == "__main__":
    unittest.main()
