"""Independent behavioral acceptance cases for the runtime's public interface."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import random
import sqlite3
import tempfile
import threading
import unittest

from agentfabric import Runtime, ToolRegistry
from agentfabric.errors import (
    IdentityConflict, IntegrityError, InvalidTransition, RuntimeBusy, ToolUnavailable,
    ValidationError,
)

try:
    from .crash_worker import ledger_rows, record_effect
except ImportError:
    from crash_worker import ledger_rows, record_effect


def workflow(*steps):
    return {"schema_version": 1, "name": "acceptance", "version": "1", "steps": list(steps)}


def step(identifier="first", *, kind="effect", value=1, version="1"):
    return {"id": identifier, "tool": "ledger" if kind == "effect" else "pure",
            "version": version, "kind": kind, "args": {"value": value}}


class AdversarialTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "runtime.db"
        self.ledger = Path(self.temporary.name) / "provider.db"

    def registry(self, effect=None, pure=None):
        registry = ToolRegistry()
        registry.register("ledger", "1", "effect", effect or (
            lambda context: record_effect(self.ledger, context)))
        registry.register("pure", "1", "pure", pure or (
            lambda context: {"value": context.args["value"]}))
        return registry

    def test_conflicting_definition_and_input_are_rejected_after_restart(self):
        """Removing admission's identity comparison must not allow new effects."""
        definition = workflow(step(value="authorized"))
        with Runtime(self.database, self.registry()) as runtime:
            runtime.submit("team", "run", definition, {"amount": 1})
        with Runtime(self.database, self.registry()) as runtime:
            before = runtime.events("team", "run")
            altered = copy.deepcopy(definition)
            altered["steps"][0]["args"]["value"] = "conflicting"
            with self.assertRaises(IdentityConflict):
                runtime.submit("team", "run", altered, {"amount": 1})
            with self.assertRaises(IdentityConflict):
                runtime.submit("team", "run", definition, {"amount": True})
            self.assertEqual(runtime.events("team", "run"), before)
            self.assertEqual(ledger_rows(self.ledger), [])
            state = runtime.run("team", "run")
        self.assertEqual(state["status"], "succeeded")
        self.assertEqual(len(ledger_rows(self.ledger)), 1)
        self.assertEqual(json.loads(ledger_rows(self.ledger)[0]["request_json"])["args"],
                         {"value": "authorized"})

    def test_mutating_admission_arguments_cannot_change_committed_dispatch(self):
        """Retaining caller-owned definition/input references would change the call."""
        definition = workflow(step(value="authorized"))
        inputs = {"nested": {"amount": 7}}
        with Runtime(self.database, self.registry()) as runtime:
            admitted = runtime.submit("team", "run", definition, inputs)
            definition["steps"][0]["args"]["value"] = "caller mutation"
            inputs["nested"]["amount"] = 999
            admitted["definition"]["steps"][0]["args"]["value"] = "return mutation"
            admitted["inputs"]["nested"]["amount"] = -1
            state = runtime.run("team", "run")
        request = json.loads(ledger_rows(self.ledger)[0]["request_json"])
        self.assertEqual(request, {"inputs": {"nested": {"amount": 7}},
                                   "args": {"value": "authorized"}})
        self.assertEqual(state["inputs"], {"nested": {"amount": 7}})

    def test_registry_version_mismatch_does_not_persist_an_effect_intent(self):
        """Checking the registry after intent persistence would strand safe work."""
        with Runtime(self.database, self.registry()) as runtime:
            runtime.submit("team", "run", workflow(step(version="2")), {})
            before = runtime.events("team", "run")
            with self.assertRaises(ToolUnavailable):
                runtime.run("team", "run")
            self.assertEqual(runtime.events("team", "run"), before)
            self.assertEqual(runtime.replay("team", "run")["status"], "pending")
        self.assertEqual(ledger_rows(self.ledger), [])

    def test_registry_kind_mismatch_cannot_dispatch_an_effect_as_pure(self):
        """Ignoring registered kind could omit durable intent for an external call."""
        changed = step()
        changed["kind"] = "pure"
        with Runtime(self.database, self.registry()) as runtime:
            runtime.submit("team", "run", workflow(changed), {})
            before = runtime.events("team", "run")
            with self.assertRaises(ToolUnavailable):
                runtime.run("team", "run")
            self.assertEqual(runtime.events("team", "run"), before)
        self.assertEqual(ledger_rows(self.ledger), [])

    def test_adapter_context_mutation_does_not_rewrite_prior_outcomes(self):
        """Shallow copies expose committed input and earlier results to adapters."""
        captured = []

        def pure(context):
            if context.step_id == "first":
                value = {"nested": {"value": 5}}
                captured.append(value)
                return value
            context.inputs["nested"]["value"] = 99
            context.args["value"]["nested"] = "changed"
            context.outputs["first"]["nested"]["value"] = 99
            captured[0]["nested"]["value"] = 100
            return "done"

        definition = workflow(step("first", kind="pure"),
                              step("second", kind="pure", value={"nested": "original"}))
        with Runtime(self.database, self.registry(pure=pure)) as runtime:
            runtime.submit("team", "run", definition, {"nested": {"value": 1}})
            state = runtime.run("team", "run")
            replayed = runtime.replay("team", "run")
        self.assertEqual(state, replayed)
        self.assertEqual(state["status"], "succeeded")
        self.assertEqual(state["inputs"], {"nested": {"value": 1}})
        self.assertEqual(state["steps"]["first"]["result"], {"nested": {"value": 5}})
        self.assertEqual(state["definition"]["steps"][1]["args"],
                         {"value": {"nested": "original"}})

    def test_effect_exception_is_uncertain_without_secret_text_or_redispatch(self):
        """An effect exception cannot be treated as proof that no effect occurred."""
        secret = "fake-credential-must-never-enter-the-journal"

        def response_lost(context):
            record_effect(self.ledger, context)
            raise RuntimeError(secret)

        with Runtime(self.database, self.registry(effect=response_lost)) as runtime:
            runtime.submit("team", "run", workflow(step(), step("suffix")), {})
            state = runtime.run("team", "run")
            self.assertEqual(state["status"], "uncertain")
            self.assertNotIn(secret, json.dumps(runtime.events("team", "run")))
        with Runtime(self.database, self.registry()) as runtime:
            state = runtime.run("team", "run")
            self.assertEqual(state["status"], "uncertain")
            self.assertEqual(state["steps"]["suffix"]["status"], "pending")
        self.assertEqual(len(ledger_rows(self.ledger)), 1)

    def test_unserializable_effect_result_cannot_turn_into_safe_failure(self):
        """Serialization happens after dispatch and therefore can leave an effect."""
        def bad_result(context):
            record_effect(self.ledger, context)
            return {"not_json": object()}

        with Runtime(self.database, self.registry(effect=bad_result)) as runtime:
            runtime.submit("team", "run", workflow(step()), {})
            self.assertEqual(runtime.run("team", "run")["status"], "uncertain")
        with Runtime(self.database, self.registry()) as runtime:
            self.assertEqual(runtime.run("team", "run")["status"], "uncertain")
        self.assertEqual(len(ledger_rows(self.ledger)), 1)

    def test_unserializable_pure_result_is_terminal_failure(self):
        """Pure serialization failure must not leave a reusable running state."""
        with Runtime(self.database, self.registry(pure=lambda context: object())) as runtime:
            runtime.submit("team", "run", workflow(step(kind="pure"), step("suffix")), {})
            failed = runtime.run("team", "run")
            self.assertEqual(failed["status"], "failed")
            history = runtime.events("team", "run")
            self.assertEqual(runtime.run("team", "run"), failed)
            self.assertEqual(runtime.events("team", "run"), history)
        self.assertEqual(ledger_rows(self.ledger), [])

    def test_effect_persistence_failure_never_becomes_a_retryable_handler_error(self):
        """A failed outcome transaction must not cause a second external dispatch."""
        for event_kind in ("StepSucceeded", "EffectUncertain"):
            with self.subTest(event_kind=event_kind):
                database = self.database.with_name(event_kind + ".db")

                def handler(context):
                    result = record_effect(self.ledger, context)
                    if event_kind == "EffectUncertain":
                        raise RuntimeError("response lost")
                    return result

                with Runtime(database, self.registry(effect=handler)) as runtime:
                    runtime.submit("team", event_kind, workflow(step()), {})
                    runtime._store.connection.execute(
                        "CREATE TEMP TRIGGER reject_outcome BEFORE INSERT ON events "
                        f"WHEN NEW.kind='{event_kind}' "
                        "BEGIN SELECT RAISE(ABORT,'injected outcome failure'); END"
                    )
                    with self.assertRaises(sqlite3.IntegrityError):
                        runtime.run("team", event_kind)
                    original = ledger_rows(self.ledger)
                    self.assertEqual(runtime.replay("team", event_kind)["steps"]["first"]["status"], "running")
                    runtime._store.connection.execute("DROP TRIGGER reject_outcome")
                    self.assertEqual(runtime.run("team", event_kind)["status"], "uncertain")
                    self.assertEqual(runtime.run("team", event_kind)["status"], "uncertain")
                    self.assertEqual(ledger_rows(self.ledger), original)
        self.assertEqual(len(ledger_rows(self.ledger)), 2)

    def test_not_applied_resolution_preserves_key_for_explicit_retry(self):
        """A retry key derived from attempt count would create a new operation."""
        keys = []

        def before_application(context):
            keys.append(context.effect_key)
            if len(keys) == 1:
                raise RuntimeError("application definitely not reached in this fixture")
            return record_effect(self.ledger, context)

        with Runtime(self.database, self.registry(effect=before_application)) as runtime:
            runtime.submit("team", "run", workflow(step()), {})
            uncertain = runtime.run("team", "run")
            key = uncertain["steps"]["first"]["effect_key"]
            self.assertEqual(ledger_rows(self.ledger), [])
            runtime.resolve_effect("team", "run", "first", key, attempt=uncertain["steps"]["first"]["attempt"],
                                   outcome="not_applied", evidence={"source": "fixture", "reference": "1"})
            done = runtime.run("team", "run")
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(keys, [key, key])
        self.assertEqual(len(ledger_rows(self.ledger)), 1)
        self.assertEqual(done["steps"]["first"]["attempt"], 2)

    def test_invalid_or_duplicate_resolution_cannot_rewrite_history(self):
        """Accepting wrong keys or repeated resolution can fabricate progression."""
        def lose_response(context):
            record_effect(self.ledger, context)
            raise RuntimeError("response lost")

        with Runtime(self.database, self.registry(effect=lose_response)) as runtime:
            runtime.submit("team", "run", workflow(step()), {})
            state = runtime.run("team", "run")
            key = state["steps"]["first"]["effect_key"]
            before = runtime.events("team", "run")
            bad_calls = [
                ("first", "wrong-key", {"source": "ledger", "reference": "1"}),
                ("missing", key, {"source": "ledger", "reference": "1"}),
                ("first", key, {}),
                ("first", key, {"source": "", "reference": "1"}),
                ("first", key, {"source": "ledger", "reference": ""}),
            ]
            for identifier, candidate, evidence in bad_calls:
                with self.subTest(identifier=identifier, key=candidate, evidence=evidence):
                    expected = InvalidTransition if identifier == "missing" else ValidationError
                    with self.assertRaises(expected):
                        runtime.resolve_effect("team", "run", identifier, candidate, attempt=state["steps"]["first"]["attempt"],
                                               outcome="succeeded", result={"receipt": 1}, evidence=evidence)
                    self.assertEqual(runtime.events("team", "run"), before)
            for outcome in ("failed", "not_applied"):
                with self.subTest(outcome=outcome), self.assertRaises(ValidationError):
                    runtime.resolve_effect("team", "run", "first", key, attempt=state["steps"]["first"]["attempt"],
                                           outcome=outcome, result={"must_not_be_discarded": True},
                                           evidence={"source": "ledger", "reference": "1"})
                self.assertEqual(runtime.events("team", "run"), before)
            state = runtime.resolve_effect("team", "run", "first", key, attempt=state["steps"]["first"]["attempt"],
                                           outcome="succeeded", result={"receipt": 1},
                                           evidence={"source": "ledger", "reference": "1"})
            self.assertEqual(state["status"], "succeeded")
            after = runtime.events("team", "run")
            with self.assertRaises(InvalidTransition):
                runtime.resolve_effect("team", "run", "first", key, attempt=state["steps"]["first"]["attempt"],
                                       outcome="succeeded", result={"receipt": 999},
                                       evidence={"source": "ledger", "reference": "999"})
            self.assertEqual(runtime.events("team", "run"), after)
        self.assertEqual(len(ledger_rows(self.ledger)), 1)

    def test_cancelled_uncertainty_requires_resolution_and_never_runs_suffix(self):
        """Cancellation must not erase unknown effects or authorize a later step."""
        for outcome in ("succeeded", "not_applied"):
            with self.subTest(outcome=outcome):
                database = self.database.with_name(outcome + ".db")
                def unknown(context):
                    if outcome == "succeeded":
                        record_effect(self.ledger, context)
                    raise RuntimeError("unknown outcome")

                with Runtime(database, self.registry(effect=unknown)) as runtime:
                    runtime.submit("team", outcome, workflow(step(), step("suffix")), {})
                    pending = runtime.run("team", outcome)
                    key = pending["steps"]["first"]["effect_key"]
                    cancelled = runtime.cancel("team", outcome)
                    self.assertEqual(cancelled["status"], "uncertain")
                    self.assertTrue(cancelled["cancel_requested"])
                with Runtime(database, self.registry()) as runtime:
                    self.assertEqual(runtime.run("team", outcome)["status"], "uncertain")
                    resolved = runtime.resolve_effect("team", outcome, "first", key, attempt=pending["steps"]["first"]["attempt"],
                                                      outcome=outcome,
                                                      result={"receipt": 1} if outcome == "succeeded" else None,
                                                      evidence={"source": "fixture", "reference": outcome})
                    self.assertEqual(resolved["status"], "cancelled")
                    self.assertEqual(runtime.run("team", outcome), resolved)
                    self.assertEqual(resolved["steps"]["suffix"]["status"], "pending")
        self.assertEqual(len(ledger_rows(self.ledger)), 1)

    def test_reentrant_run_cannot_dispatch_a_second_run(self):
        """A callback must not bypass the runtime's single live dispatch boundary."""
        rejected = []

        def callback(context):
            if context.run_id == "outer":
                try:
                    runtime.run("team", "inner")
                except RuntimeBusy:
                    rejected.append(True)
            return record_effect(self.ledger, context)

        with Runtime(self.database, self.registry(effect=callback)) as runtime:
            runtime.submit("team", "outer", workflow(step()), {})
            runtime.submit("team", "inner", workflow(step()), {})
            done = runtime.run("team", "outer")
            self.assertEqual(done["status"], "succeeded")
            self.assertEqual(runtime.replay("team", "inner")["status"], "pending")
        self.assertEqual(rejected, [True])
        self.assertEqual([row["run_id"] for row in ledger_rows(self.ledger)], ["outer"])

    def test_reentrant_close_cannot_release_ownership_during_dispatch(self):
        """Closing in an adapter could admit another owner before outcome commit."""
        rejected = []

        def callback(context):
            try:
                runtime.close()
            except RuntimeBusy:
                rejected.append(True)
            return record_effect(self.ledger, context)

        with Runtime(self.database, self.registry(effect=callback)) as runtime:
            runtime.submit("team", "run", workflow(step()), {})
            self.assertEqual(runtime.run("team", "run")["status"], "succeeded")
        self.assertEqual(rejected, [True])
        self.assertEqual(len(ledger_rows(self.ledger)), 1)

    def test_cross_thread_commands_and_close_preserve_owner_and_pending_work(self):
        """A foreign thread cannot dispatch or release an owner's live connection."""
        results = {}
        with Runtime(self.database, self.registry()) as runtime:
            runtime.submit("team", "run", workflow(step()), {})
            before = runtime.events("team", "run")

            def other_thread():
                for name, call in (("run", lambda: runtime.run("team", "run")),
                                   ("close", runtime.close)):
                    try:
                        call()
                        results[name] = "accepted"
                    except Exception as error:
                        results[name] = type(error).__name__

            thread = threading.Thread(target=other_thread, daemon=True)
            thread.start()
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive(), "Cross-thread rejection hung")
            self.assertEqual(results, {"run": "RuntimeBusy", "close": "RuntimeBusy"})
            self.assertEqual(runtime.events("team", "run"), before)
            self.assertEqual(ledger_rows(self.ledger), [])
            with self.assertRaises(RuntimeBusy):
                Runtime(self.database, self.registry())
            self.assertEqual(runtime.run("team", "run")["status"], "succeeded")
        self.assertEqual(len(ledger_rows(self.ledger)), 1)

    def test_replay_uses_no_provider_or_registry_and_does_not_mutate_history(self):
        """Replay must not turn recorded work into new tool invocations."""
        with Runtime(self.database, self.registry()) as runtime:
            runtime.submit("team", "run", workflow(step(), step("suffix", kind="pure")), {})
            expected = runtime.run("team", "run")
            runtime.checkpoint("team", "run", at_seq=2)
            history = runtime.events("team", "run")
        with Runtime(self.database) as runtime:
            self.assertEqual(runtime.replay("team", "run", use_checkpoint=True), expected)
            self.assertEqual(runtime.replay("team", "run", use_checkpoint=False), expected)
            self.assertEqual(runtime.events("team", "run"), history)
        self.assertEqual(len(ledger_rows(self.ledger)), 1)

    def test_generated_historical_checkpoint_suffix_equivalence(self):
        """Prefix snapshots must not skip or double-apply later recorded outcomes."""
        for seed in range(12):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                count = rng.randint(2, 7)
                definition = workflow(*[
                    step(f"step-{index}", kind=rng.choice(("effect", "pure")),
                         value={"seed": seed, "sample": rng.randint(-20, 20)})
                    for index in range(count)
                ])
                with Runtime(self.database, self.registry()) as runtime:
                    run_id = f"generated-{seed}"
                    runtime.submit("team", run_id, definition, {"seed": seed})
                    prefix = runtime.run("team", run_id, max_steps=1)
                    self.assertNotEqual(prefix["status"], "succeeded")
                    checkpoint = runtime.checkpoint("team", run_id)
                    self.assertEqual(checkpoint["seq"], prefix["seq"])
                    completed = runtime.run("team", run_id)
                    self.assertEqual(completed["status"], "succeeded")
                    self.assertGreater(completed["seq"], prefix["seq"])
                    for item in definition["steps"]:
                        result = completed["steps"][item["id"]]["result"]
                        self.assertEqual(result["value"], item["args"]["value"])
                    self.assertEqual(runtime.replay("team", run_id, use_checkpoint=True), completed)
                    self.assertEqual(runtime.replay("team", run_id, use_checkpoint=False), completed)

    def test_forged_snapshot_with_recomputed_digest_fails_historical_validation(self):
        """A snapshot's own checksum is not evidence of prefix equivalence."""
        with Runtime(self.database, self.registry()) as runtime:
            runtime.submit("team", "run", workflow(step(), step("suffix")), {"x": 1})
            running = runtime.run("team", "run", max_steps=1)
            runtime.checkpoint("team", "run", at_seq=running["seq"])
            state_before_suffix = running
            runtime.run("team", "run")
        connection = sqlite3.connect(self.database)
        try:
            row = connection.execute("SELECT state_json FROM checkpoints").fetchone()
            forged = json.loads(row[0])
            # The suffix will overwrite this field. A replay implementation
            # that skips historical-prefix validation would therefore accept
            # the forged snapshot and still match the final projection.
            forged["steps"]["suffix"]["result"] = {"receipt": 999, "value": "forged"}
            # Deliberately independent of production canonical()/digest().
            serialized = json.dumps(forged, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=True, allow_nan=False)
            checksum = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
            connection.execute("UPDATE checkpoints SET state_json=?,state_hash=?", (serialized, checksum))
            connection.commit()
        finally:
            connection.close()
        with Runtime(self.database, self.registry()) as runtime:
            with self.assertRaises(IntegrityError):
                runtime.replay("team", "run", use_checkpoint=True)
            with self.assertRaises(IntegrityError):
                runtime.run("team", "run")
            verified_history = runtime.replay("team", "run", use_checkpoint=False)
            self.assertEqual(verified_history["steps"]["first"]["result"], {"receipt": 1, "value": 1})
            self.assertEqual(verified_history["steps"]["suffix"]["status"], "succeeded")
            self.assertEqual(verified_history["steps"]["first"]["result"], {"receipt": 1, "value": 1})
        self.assertEqual(len(ledger_rows(self.ledger)), 2)


if __name__ == "__main__":
    unittest.main()
