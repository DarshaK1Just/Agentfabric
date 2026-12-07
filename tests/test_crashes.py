"""SIGKILL acceptance tests at real persistence and external-effect boundaries."""

from __future__ import annotations

import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import unittest

from agentfabric import Runtime, ToolRegistry
from agentfabric.errors import ValidationError
from agentfabric.errors import RunNotFound, RuntimeBusy

try:
    from .crash_worker import ledger_rows, record_effect
except ImportError:
    from crash_worker import ledger_rows, record_effect


ROOT = Path(__file__).resolve().parents[1]
WORKER = Path(__file__).with_name("crash_worker.py")


def crash_definition(*, pure_first=False):
    return {
        "schema_version": 1, "name": "crash-acceptance", "version": "1", "steps": [
            {"id": "first", "tool": "pure" if pure_first else "ledger",
             "version": "1", "kind": "pure" if pure_first else "effect",
             "args": {"value": "first"}},
            {"id": "suffix", "tool": "ledger", "version": "1", "kind": "effect",
             "args": {"value": "suffix"}},
        ],
    }


@unittest.skipUnless(os.name == "posix", "S01 process ownership targets POSIX")
class CrashTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "runtime.db"
        self.ledger = Path(self.temporary.name) / "provider.db"

    def registry(self):
        registry = ToolRegistry()
        registry.register("ledger", "1", "effect", lambda context: record_effect(self.ledger, context))
        registry.register("pure", "1", "pure", lambda context: {"value": "pure-result"})
        return registry

    @staticmethod
    def stop_process(process):
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()

    def worker_at(self, scenario):
        process = subprocess.Popen(
            [sys.executable, "-u", str(WORKER), scenario, str(self.database), str(self.ledger)],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
        )
        self.addCleanup(self.stop_process, process)
        readable, _, _ = select.select([process.stdout], [], [], 10)
        if not readable:
            process.kill()
            stdout, stderr = process.communicate(timeout=5)
            self.fail(f"Worker did not reach {scenario}; stdout={stdout!r}, stderr={stderr!r}")
        line = process.stdout.readline().rstrip("\n")
        if line != "BOUNDARY " + scenario:
            if process.poll() is None:
                process.kill()
            stdout, stderr = process.communicate(timeout=5)
            self.fail(f"Wrong crash handshake: {line!r}; stdout={stdout!r}, stderr={stderr!r}")
        self.assertIsNone(process.poll(), "Worker exited instead of pausing at its boundary")
        return process

    def kill_at(self, scenario):
        process = self.worker_at(scenario)
        process.kill()
        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, -signal.SIGKILL)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")

    def test_kill_during_admission_leaves_no_partial_run(self):
        """Committing admission piecemeal would leave a run without its journal."""
        self.kill_at("during_admission")
        self.assertEqual(ledger_rows(self.ledger), [])
        with Runtime(self.database, self.registry()) as runtime:
            with self.assertRaises(RunNotFound):
                runtime.replay("team", "run")
            runtime.submit("team", "run", crash_definition(), {"case": "crash"})
            self.assertEqual(runtime.run("team", "run")["status"], "succeeded")
        self.assertEqual([row["step_id"] for row in ledger_rows(self.ledger)], ["first", "suffix"])

    def test_kill_before_intent_recovers_eligible_work_without_prior_dispatch(self):
        """Claiming an effect separately from its intent can strand pre-intent work."""
        self.kill_at("before_intent")
        self.assertEqual(ledger_rows(self.ledger), [])
        with Runtime(self.database, self.registry()) as runtime:
            state = runtime.replay("team", "run")
            self.assertEqual(state["steps"]["first"]["status"], "pending")
            self.assertEqual(state["steps"]["first"]["effect_key"], None)
            self.assertEqual(runtime.run("team", "run")["status"], "succeeded")
        self.assertEqual([row["step_id"] for row in ledger_rows(self.ledger)], ["first", "suffix"])

    def test_kill_inside_intent_transaction_rolls_back_event_and_projection(self):
        """An uncommitted intent must not become a durable half-transition."""
        self.kill_at("during_intent")
        self.assertEqual(ledger_rows(self.ledger), [])
        with Runtime(self.database, self.registry()) as runtime:
            state = runtime.replay("team", "run")
            self.assertEqual(state["status"], "pending")
            self.assertEqual([event["kind"] for event in runtime.events("team", "run")], ["RunAdmitted"])
            self.assertEqual(runtime.run("team", "run")["status"], "succeeded")
        self.assertEqual([row["step_id"] for row in ledger_rows(self.ledger)], ["first", "suffix"])

    def test_kill_after_intent_does_not_assume_dispatch_was_absent(self):
        """Blindly rerunning a pending intent is unsafe even when this fixture did not call."""
        self.kill_at("after_intent")
        self.assertEqual(ledger_rows(self.ledger), [])
        with Runtime(self.database, self.registry()) as runtime:
            persisted = runtime.replay("team", "run")
            self.assertEqual(persisted["steps"]["first"]["status"], "running")
            key = persisted["steps"]["first"]["effect_key"]
            recovered = runtime.run("team", "run")
            self.assertEqual(recovered["status"], "uncertain")
            self.assertEqual(runtime.run("team", "run"), recovered)
            self.assertEqual(ledger_rows(self.ledger), [])
            runtime.resolve_effect("team", "run", "first", key, attempt=recovered["steps"]["first"]["attempt"], outcome="not_applied",
                                   evidence={"source": "controlled-crash-fixture", "reference": "before-provider"})
            self.assertEqual(runtime.run("team", "run")["status"], "succeeded")
        rows = ledger_rows(self.ledger)
        self.assertEqual([row["step_id"] for row in rows], ["first", "suffix"])
        self.assertEqual(rows[0]["effect_key"], key)

    def test_kill_after_remote_effect_never_blindly_repeats_physical_effect(self):
        """The independent non-idempotent ledger exposes any unsafe redispatch."""
        self.kill_at("after_provider")
        original = ledger_rows(self.ledger)
        self.assertEqual(len(original), 1)
        for _ in range(2):
            with Runtime(self.database, self.registry()) as runtime:
                state = runtime.run("team", "run")
                self.assertEqual(state["status"], "uncertain")
                self.assertEqual(state["steps"]["suffix"]["status"], "pending")
            self.assertEqual(ledger_rows(self.ledger), original)
        with Runtime(self.database, self.registry()) as runtime:
            key = state["steps"]["first"]["effect_key"]
            self.assertEqual(key, original[0]["effect_key"])
            runtime.resolve_effect("team", "run", "first", key, attempt=state["steps"]["first"]["attempt"], outcome="succeeded",
                                   result={"receipt": original[0]["ordinal"], "value": "first"},
                                   evidence={"source": "provider-ledger", "reference": str(original[0]["ordinal"])})
            self.assertEqual(runtime.run("team", "run")["status"], "succeeded")
        self.assertEqual([row["step_id"] for row in ledger_rows(self.ledger)], ["first", "suffix"])

    def test_invalid_resolution_of_crash_left_intent_does_not_commit_recovery(self):
        """Invalid evidence must not cause a hidden recovery write before rejection."""
        self.kill_at("after_intent")
        with Runtime(self.database, self.registry()) as runtime:
            original = runtime.events("team", "run")
            key = runtime.replay("team", "run")["steps"]["first"]["effect_key"]
            for candidate, evidence in (("wrong-key", {"source": "fixture", "reference": "1"}),
                                        (key, {})):
                with self.subTest(key=candidate, evidence=evidence):
                    with self.assertRaises(ValidationError):
                        runtime.resolve_effect("team", "run", "first", candidate, attempt=1,
                                               outcome="not_applied", evidence=evidence)
                    self.assertEqual(runtime.events("team", "run"), original)
            resolved = runtime.resolve_effect(
                "team", "run", "first", key, attempt=1, outcome="not_applied",
                evidence={"source": "controlled-crash-fixture", "reference": "before-provider"})
            self.assertEqual(resolved["steps"]["first"]["status"], "pending")
            self.assertEqual([event["kind"] for event in runtime.events("team", "run")],
                             ["RunAdmitted", "EffectIntent", "EffectUncertain", "EffectResolved"])
        self.assertEqual(ledger_rows(self.ledger), [])

    def test_kill_inside_outcome_transaction_recovers_original_pending_intent(self):
        """A written but uncommitted outcome is not evidence of durable completion."""
        self.kill_at("during_outcome")
        original = ledger_rows(self.ledger)
        self.assertEqual(len(original), 1)
        with Runtime(self.database, self.registry()) as runtime:
            state = runtime.replay("team", "run")
            self.assertEqual(state["steps"]["first"]["status"], "running")
            self.assertEqual([event["kind"] for event in runtime.events("team", "run")],
                             ["RunAdmitted", "EffectIntent"])
            self.assertEqual(runtime.run("team", "run")["status"], "uncertain")
        self.assertEqual(ledger_rows(self.ledger), original)

    def test_kill_inside_uncertain_transaction_still_prevents_redispatch(self):
        """Recovery cannot rely on an uncertainty event that never committed."""
        self.kill_at("during_uncertain")
        original = ledger_rows(self.ledger)
        self.assertEqual(len(original), 1)
        with Runtime(self.database, self.registry()) as runtime:
            self.assertEqual(runtime.replay("team", "run")["steps"]["first"]["status"], "running")
            state = runtime.run("team", "run")
            self.assertEqual(state["status"], "uncertain")
            self.assertEqual(runtime.run("team", "run"), state)
            kinds = [event["kind"] for event in runtime.events("team", "run")]
            self.assertEqual(kinds.count("EffectUncertain"), 1)
        with Runtime(self.database, self.registry()) as runtime:
            self.assertEqual(runtime.run("team", "run")["status"], "uncertain")
        self.assertEqual(ledger_rows(self.ledger), original)

    def test_kill_after_uncertainty_commit_preserves_suspension(self):
        """A committed uncertain result must not be reopened on another restart."""
        self.kill_at("after_uncertain")
        original = ledger_rows(self.ledger)
        self.assertEqual(len(original), 1)
        with Runtime(self.database, self.registry()) as runtime:
            history = runtime.events("team", "run")
            self.assertEqual(runtime.run("team", "run")["status"], "uncertain")
            self.assertEqual(runtime.events("team", "run"), history)
        self.assertEqual(ledger_rows(self.ledger), original)

    def test_kill_after_outcome_commit_runs_only_the_unfinished_suffix(self):
        """Re-executing the last committed step would duplicate its physical effect."""
        self.kill_at("after_outcome")
        original = ledger_rows(self.ledger)
        self.assertEqual(len(original), 1)
        with Runtime(self.database, self.registry()) as runtime:
            before = runtime.replay("team", "run")
            self.assertEqual(before["steps"]["first"]["status"], "succeeded")
            self.assertEqual(before["steps"]["suffix"]["status"], "pending")
            runtime.checkpoint("team", "run", at_seq=2)
            done = runtime.run("team", "run")
            self.assertEqual(done["status"], "succeeded")
            self.assertEqual(runtime.replay("team", "run", use_checkpoint=True), done)
            self.assertEqual(runtime.replay("team", "run", use_checkpoint=False), done)
        rows = ledger_rows(self.ledger)
        self.assertEqual([row["step_id"] for row in rows], ["first", "suffix"])
        self.assertEqual(rows[0], original[0])

    def test_kill_after_pure_started_can_safely_rerun_pure_step(self):
        """Pure work killed after its start record must not remain permanently running."""
        self.kill_at("after_pure_started")
        self.assertEqual(ledger_rows(self.ledger), [])
        with Runtime(self.database, self.registry()) as runtime:
            self.assertEqual(runtime.replay("team", "run")["steps"]["first"]["status"], "running")
            done = runtime.run("team", "run")
            self.assertEqual(done["status"], "succeeded")
            self.assertEqual(done["steps"]["first"]["result"], {"value": "pure-result"})
            self.assertEqual(done["steps"]["first"]["attempt"], 2)
            kinds = [event["kind"] for event in runtime.events("team", "run")]
            self.assertEqual(kinds.count("PureRecovered"), 1)
        self.assertEqual([row["step_id"] for row in ledger_rows(self.ledger)], ["suffix"])

    def test_competing_owner_is_rejected_and_sigkill_releases_ownership(self):
        """SQLite write serialization alone must not allow two external dispatchers."""
        process = self.worker_at("hold_owner")
        with self.assertRaises(RuntimeBusy):
            Runtime(self.database, self.registry())
        self.assertEqual(ledger_rows(self.ledger), [])
        process.kill()
        process.communicate(timeout=5)
        self.assertEqual(process.returncode, -signal.SIGKILL)
        with Runtime(self.database, self.registry()) as runtime:
            self.assertEqual(runtime.run("team", "run")["status"], "succeeded")
        self.assertEqual(len(ledger_rows(self.ledger)), 2)

    @unittest.skipUnless(hasattr(os, "fork"), "fork is required for inherited-owner validation")
    def test_forked_runtime_rejects_calls_without_unlocking_parent(self):
        """The child's inherited descriptor must not release the parent's flock."""
        with Runtime(self.database, self.registry()) as runtime:
            runtime.submit("team", "run", crash_definition(), {"case": "crash"})
            read_fd, write_fd = os.pipe()
            child = os.fork()
            if child == 0:
                os.close(read_fd)
                results = {}
                calls = {
                    "submit": lambda: runtime.submit("team", "other", crash_definition(), {}),
                    "run": lambda: runtime.run("team", "run"),
                    "replay": lambda: runtime.replay("team", "run"),
                    "events": lambda: runtime.events("team", "run"),
                    "checkpoint": lambda: runtime.checkpoint("team", "run"),
                    "cancel": lambda: runtime.cancel("team", "run"),
                    "resolve": lambda: runtime.resolve_effect(
                        "team", "run", "first", "wrong", attempt=1, outcome="not_applied",
                        evidence={"source": "fixture", "reference": "1"}),
                    "close": runtime.close,
                    "new_owner": lambda: Runtime(self.database, self.registry()),
                }
                try:
                    for name, call in calls.items():
                        try:
                            call()
                            results[name] = "accepted"
                        except BaseException as error:
                            results[name] = type(error).__name__
                    os.write(write_fd, json.dumps(results).encode("ascii"))
                finally:
                    os.close(write_fd)
                    os._exit(0)
            os.close(write_fd)
            try:
                readable, _, _ = select.select([read_fd], [], [], 5)
                if not readable:
                    os.kill(child, signal.SIGKILL)
                    self.fail("Inherited runtime call hung instead of rejecting forked use")
                result = json.loads(os.read(read_fd, 8192).decode("ascii"))
            finally:
                os.close(read_fd)
                _, status = os.waitpid(child, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
            with self.assertRaises(RuntimeBusy):
                Runtime(self.database, self.registry())
            self.assertEqual(runtime.run("team", "run")["status"], "succeeded")
            expected = {name: "RuntimeBusy" for name in (
                "submit", "run", "replay", "events", "checkpoint", "cancel", "resolve", "new_owner")}
            # Harmless child-side descriptor cleanup is deliberately permitted;
            # operational use and opening a competing owner must still fail.
            expected["close"] = "accepted"
            self.assertEqual(result, expected)
        self.assertEqual(len(ledger_rows(self.ledger)), 2)


if __name__ == "__main__":
    unittest.main()
