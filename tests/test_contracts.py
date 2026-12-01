"""Behavioral contracts for bounded JSON and deterministic state transitions."""

import copy
import hashlib
import unittest

from agentfabric.codec import canonical, clone, digest, identifier, validate_definition
from agentfabric.errors import AgentFabricError, InvalidTransition, ValidationError
from agentfabric.state import effect_key, reduce_event


def definition(*kinds):
    return {
        "schema_version": 1,
        "name": "sample",
        "version": "1",
        "steps": [
            {"id": f"s{i}", "tool": "sample.tool", "version": "1", "kind": kind}
            for i, kind in enumerate(kinds or ("pure",))
        ],
    }


def admitted(*kinds, inputs=None):
    return reduce_event(
        None,
        "RunAdmitted",
        {
            "namespace": "team",
            "run_id": "r1",
            "definition": definition(*kinds),
            "inputs": {} if inputs is None else inputs,
        },
        1,
    )


def transition(state, kind, **payload):
    return reduce_event(state, kind, payload, state["seq"] + 1)


class CodecTests(unittest.TestCase):
    def test_canonical_identity_sorts_keys_and_preserves_number_representation(self):
        self.assertEqual(canonical({"z": [True, None], "a": "é"}),
                         '{"a":"\\u00e9","z":[true,null]}')
        self.assertNotEqual(canonical(1), canonical(1.0))
        self.assertEqual(digest({}),
                         "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a")
        self.assertEqual(digest({"a": 1, "b": 2}), digest({"b": 2, "a": 1}))

    def test_clone_detaches_every_mutable_value(self):
        source = {"items": [{"value": 3}]}
        detached = clone(source)
        detached["items"][0]["value"] = 9
        self.assertEqual(source, {"items": [{"value": 3}]})

    def test_rejects_non_json_values_and_nonfinite_numbers(self):
        class Number(int):
            pass

        invalid = [float("nan"), float("inf"), float("-inf"), {1: "x"},
                   (1, 2), {1}, b"secret", object(), Number(1)]
        for value in invalid:
            with self.subTest(type=type(value).__name__):
                with self.assertRaises(ValidationError):
                    canonical(value)

    def test_rejects_cycles_and_excessive_depth(self):
        cycle = []
        cycle.append(cycle)
        with self.assertRaises(ValidationError):
            canonical(cycle)
        nested = None
        for _ in range(64):
            nested = [nested]
        canonical(nested)
        with self.assertRaises(ValidationError):
            canonical([nested])

    def test_limits_serialized_bytes_and_allows_internal_envelopes(self):
        allowed = "x" * (1048576 - 2)
        self.assertEqual(len(canonical(allowed)), 1048576)
        with self.assertRaises(ValidationError):
            canonical(allowed + "x")
        with self.assertRaises(ValidationError):
            canonical("é" * 175000)
        internal = {"left": "x" * 600000, "right": "y" * 600000}
        self.assertGreater(len(canonical(internal, max_bytes=None, max_depth=80)), 1048576)
        self.assertEqual(len(digest(internal)), 64)

    def test_json_errors_do_not_include_payload_text(self):
        marker = "private-credential-do-not-log"
        with self.assertRaises(ValidationError) as caught:
            canonical({marker: object()})
        self.assertNotIn(marker, str(caught.exception))

    def test_identifier_requires_bounded_ascii_text(self):
        self.assertEqual(identifier("A_9.a-z"), "A_9.a-z")
        self.assertEqual(identifier("x" * 128), "x" * 128)
        for value in ["", "x" * 129, "space here", "é", "x/y", "a\n", 1, True, None]:
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    identifier(value)

    def test_definition_normalizes_args_without_mutating_the_caller(self):
        source = definition("pure", "effect")
        normalized = validate_definition(source)
        self.assertEqual(normalized["steps"][0]["args"], {})
        self.assertNotIn("args", source["steps"][0])
        normalized["steps"][0]["args"]["changed"] = True
        self.assertNotIn("args", source["steps"][0])

    def test_definition_does_not_normalize_unsupported_object_keys(self):
        class StringKey(str):
            pass

        source = definition()
        source[StringKey("name")] = source.pop("name")
        with self.assertRaises(ValidationError):
            validate_definition(source)

    def test_definition_rejects_schema_and_step_ambiguities(self):
        cases = []
        for value in [0, 3, True, "1", None]:
            item = definition()
            item["schema_version"] = value
            cases.append(item)
        for field in ["schema_version", "name", "version", "steps"]:
            item = definition()
            del item[field]
            cases.append(item)
        item = definition()
        item["unknown"] = "private"
        cases.append(item)
        for field in ["id", "tool", "version", "kind"]:
            item = definition()
            del item["steps"][0][field]
            cases.append(item)
        for field, value in [("unknown", 1), ("kind", "async"), ("id", "bad/id"),
                             ("version", 1), ("tool", ""), ("args", {1: "bad"})]:
            item = definition()
            item["steps"][0][field] = value
            cases.append(item)
        for steps in [[], {}, "steps"]:
            item = definition()
            item["steps"] = steps
            cases.append(item)
        item = definition("pure", "effect")
        item["steps"][1]["id"] = "s0"
        cases.append(item)
        for item in cases:
            with self.subTest(item=item):
                with self.assertRaises(ValidationError):
                    validate_definition(item)
        maximum = definition()
        maximum["steps"] = [
            {"id": f"s{index}", "tool": "sample.tool", "version": "v1", "kind": "pure"}
            for index in range(256)
        ]
        self.assertEqual(len(validate_definition(maximum)["steps"]), 256)
        maximum["steps"].append(
            {"id": "s256", "tool": "sample.tool", "version": "v1", "kind": "pure"}
        )
        with self.assertRaises(ValidationError):
            validate_definition(maximum)


class StateTests(unittest.TestCase):
    def test_admission_initializes_complete_detached_state(self):
        inputs = {"values": [3]}
        source = definition("pure", "effect")
        state = reduce_event(None, "RunAdmitted", {
            "namespace": "team", "run_id": "r1", "definition": source, "inputs": inputs,
        }, 1)
        self.assertEqual(set(state), {"namespace", "run_id", "definition", "inputs",
                                     "definition_hash", "input_hash", "status",
                                     "cancel_requested", "seq", "steps"})
        self.assertEqual(state["status"], "pending")
        self.assertFalse(state["cancel_requested"])
        self.assertEqual(state["seq"], 1)
        self.assertEqual(state["steps"]["s0"], {
            "status": "pending", "attempt": 0, "effect_key": None,
            "result": None, "error": None,
        })
        inputs["values"].append(9)
        source["steps"][0]["tool"] = "changed"
        self.assertEqual(state["inputs"], {"values": [3]})
        self.assertEqual(state["definition"]["steps"][0]["tool"], "sample.tool")

    def test_admission_bounds_each_user_value_not_the_combined_state(self):
        source = definition()
        source["steps"][0]["args"] = {"large": "x" * 600000}
        state = reduce_event(None, "RunAdmitted", {
            "namespace": "team", "run_id": "r1", "definition": source,
            "inputs": {"large": "y" * 600000},
        }, 1)
        self.assertEqual(state["status"], "pending")
        started = transition(state, "PureStarted", step_id="s0")
        self.assertEqual(started["steps"]["s0"]["status"], "running")

    def test_only_the_first_incomplete_step_can_start(self):
        state = admitted("pure", "effect")
        with self.assertRaises(InvalidTransition):
            transition(state, "EffectIntent", step_id="s1", effect_key=effect_key(state, "s1"))
        started = transition(state, "PureStarted", step_id="s0")
        self.assertEqual(started["status"], "running")
        self.assertEqual(started["steps"]["s0"]["attempt"], 1)
        self.assertEqual(state["steps"]["s0"]["status"], "pending")
        with self.assertRaises(InvalidTransition):
            transition(started, "PureStarted", step_id="s0")

    def test_pure_recovery_permits_a_new_attempt(self):
        running = transition(admitted(), "PureStarted", step_id="s0")
        recovered = transition(running, "PureRecovered", step_id="s0")
        self.assertEqual(recovered["steps"]["s0"]["status"], "pending")
        self.assertEqual(recovered["steps"]["s0"]["attempt"], 1)
        restarted = transition(recovered, "PureStarted", step_id="s0")
        result = {"values": [1, 2]}
        done = transition(restarted, "StepSucceeded", step_id="s0", result=result)
        result["values"].append(3)
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(done["steps"]["s0"]["attempt"], 2)
        self.assertEqual(done["steps"]["s0"]["result"], {"values": [1, 2]})

    def test_pure_failure_records_only_error_category(self):
        running = transition(admitted(), "PureStarted", step_id="s0")
        failed = transition(running, "StepFailed", step_id="s0", error={"type": "ValueError"})
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["steps"]["s0"]["status"], "failed")
        self.assertEqual(failed["steps"]["s0"]["error"], {"type": "ValueError"})
        with self.assertRaises(ValidationError):
            transition(running, "StepFailed", step_id="s0",
                       error={"type": "ValueError", "message": "private-token"})

    def test_effect_key_uses_structured_identity_and_excludes_attempt(self):
        identity = {"namespace": "team", "run_id": "r1", "definition_hash": "abcdef"}
        expected = hashlib.sha256(b'["team","r1","abcdef","s0"]').hexdigest()
        self.assertEqual(effect_key(identity, "s0"), expected)
        identity["attempt"] = 10
        self.assertEqual(effect_key(identity, "s0"), expected)
        identity["namespace"] = "team2"
        self.assertNotEqual(effect_key(identity, "s0"), expected)

    def test_effect_intent_requires_exact_key_and_records_it_before_result(self):
        state = admitted("effect")
        with self.assertRaises(ValidationError):
            transition(state, "EffectIntent", step_id="s0", effect_key="f" * 64)
        key = effect_key(state, "s0")
        running = transition(state, "EffectIntent", step_id="s0", effect_key=key)
        self.assertEqual(running["steps"]["s0"]["effect_key"], key)
        self.assertEqual(running["steps"]["s0"]["attempt"], 1)
        self.assertEqual(running["steps"]["s0"]["status"], "running")
        succeeded = transition(running, "StepSucceeded", step_id="s0", result={"receipt": 1})
        self.assertEqual(succeeded["status"], "succeeded")

    def test_effect_keys_must_be_plain_json_strings(self):
        class ForgedKey:
            def __eq__(self, other):
                return True

            def __ne__(self, other):
                return False

        class StringKey(str):
            pass

        state = admitted("effect")
        for key in [ForgedKey(), StringKey(effect_key(state, "s0"))]:
            with self.subTest(key_type=type(key).__name__, event="intent"):
                with self.assertRaises(ValidationError):
                    transition(state, "EffectIntent", step_id="s0", effect_key=key)
            with self.subTest(key_type=type(key).__name__, event="resolution"):
                with self.assertRaises(ValidationError):
                    self.resolve(self.uncertain(), "succeeded", effect_key=key)

    def test_effect_generic_failure_can_only_become_uncertain(self):
        state = admitted("effect")
        running = transition(state, "EffectIntent", step_id="s0", effect_key=effect_key(state, "s0"))
        with self.assertRaises(InvalidTransition):
            transition(running, "StepFailed", step_id="s0", error={"type": "OSError"})
        with self.assertRaises(InvalidTransition):
            transition(running, "PureRecovered", step_id="s0")
        uncertain = transition(running, "EffectUncertain", step_id="s0", error={"type": "OSError"})
        self.assertEqual(uncertain["status"], "uncertain")
        self.assertEqual(uncertain["steps"]["s0"]["status"], "uncertain")
        with self.assertRaises(InvalidTransition):
            transition(uncertain, "EffectIntent", step_id="s0", effect_key=effect_key(state, "s0"))

    def uncertain(self, *kinds):
        state = admitted(*(kinds or ("effect",)))
        running = transition(state, "EffectIntent", step_id="s0", effect_key=effect_key(state, "s0"))
        return transition(running, "EffectUncertain", step_id="s0", error={"type": "Interrupted"})

    def resolve(self, state, resolution, result=None, **changes):
        payload = {"step_id": "s0", "effect_key": state["steps"]["s0"]["effect_key"],
                   "attempt": state["steps"]["s0"]["attempt"],
                   "outcome": resolution, "result": result,
                   "evidence": {"source": "ledger", "reference": "receipt-1"}}
        payload.update(changes)
        return transition(state, "EffectResolved", **payload)

    def test_effect_resolution_requires_evidence_and_exact_pending_key(self):
        state = self.uncertain()
        for changes in [
            {"effect_key": "0" * 64}, {"outcome": "unknown"},
            {"attempt": 0}, {"attempt": 1.0},
            {"evidence": {}}, {"evidence": {"source": "", "reference": "r"}},
            {"evidence": {"source": "ledger", "reference": "  "}},
            {"evidence": {"source": "ledger", "reference": 1}},
            {"evidence": {"source": "ledger", "reference": "r", "extra": True}},
        ]:
            with self.subTest(changes=changes):
                with self.assertRaises(ValidationError):
                    self.resolve(state, "succeeded", **changes)
        for outcome in ["failed", "not_applied"]:
            with self.assertRaises(ValidationError):
                self.resolve(state, outcome, result="discarded")

    def test_confirmed_effect_success_and_failure_are_terminal(self):
        for outcome, expected_status in [("succeeded", "succeeded"), ("failed", "failed")]:
            with self.subTest(outcome=outcome):
                state = self.uncertain()
                done = self.resolve(state, outcome, result={"id": 9} if outcome == "succeeded" else None)
                self.assertEqual(done["status"], expected_status)
                self.assertEqual(done["steps"]["s0"]["status"], expected_status)
                if outcome == "failed":
                    self.assertEqual(done["steps"]["s0"]["error"], {"type": "ConfirmedEffectFailure"})
                else:
                    self.assertIsNone(done["steps"]["s0"]["error"])
                    self.assertEqual(done["steps"]["s0"]["result"], {"id": 9})
                with self.assertRaises(InvalidTransition):
                    self.resolve(done, outcome)

    def test_confirmed_nonapplication_reuses_the_stable_effect_key(self):
        state = self.uncertain()
        key = state["steps"]["s0"]["effect_key"]
        pending = self.resolve(state, "not_applied")
        self.assertEqual(pending["status"], "running")
        self.assertEqual(pending["steps"]["s0"], {
            "status": "pending", "attempt": 1, "effect_key": key,
            "result": None, "error": None,
        })
        retried = transition(pending, "EffectIntent", step_id="s0", effect_key=key)
        self.assertEqual(retried["steps"]["s0"]["attempt"], 2)
        self.assertEqual(retried["steps"]["s0"]["effect_key"], key)

    def test_cancellation_is_terminal_without_an_outstanding_effect(self):
        for state in [admitted(), transition(admitted(), "PureStarted", step_id="s0")]:
            cancelled = transition(state, "CancelRequested")
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertTrue(cancelled["cancel_requested"])
            with self.assertRaises(InvalidTransition):
                transition(cancelled, "PureStarted", step_id="s0")

    def test_cancellation_preserves_effect_uncertainty_until_resolution(self):
        state = admitted("effect", "pure")
        running = transition(state, "EffectIntent", step_id="s0", effect_key=effect_key(state, "s0"))
        for outstanding in [running, self.uncertain("effect", "pure")]:
            cancelled = transition(outstanding, "CancelRequested")
            self.assertEqual(cancelled["status"], "uncertain")
            self.assertEqual(cancelled["steps"]["s0"]["status"], "uncertain")
            self.assertTrue(cancelled["cancel_requested"])
            for outcome in ["succeeded", "not_applied"]:
                resolved = self.resolve(cancelled, outcome)
                self.assertEqual(resolved["status"], "cancelled")
                self.assertEqual(resolved["steps"]["s1"]["status"], "pending")
                with self.assertRaises(InvalidTransition):
                    transition(resolved, "PureStarted", step_id="s1")

    def test_every_terminal_status_rejects_further_events(self):
        running = transition(admitted(), "PureStarted", step_id="s0")
        terminal_states = [
            transition(running, "StepSucceeded", step_id="s0", result=None),
            transition(running, "StepFailed", step_id="s0", error={"type": "ValueError"}),
            transition(admitted(), "CancelRequested"),
        ]
        for state in terminal_states:
            for event, payload in [("CancelRequested", {}), ("PureRecovered", {"step_id": "s0"}),
                                   ("PureStarted", {"step_id": "s0"})]:
                with self.subTest(status=state["status"], event=event):
                    with self.assertRaises(InvalidTransition):
                        transition(state, event, **payload)

    def test_sequence_must_be_exact_next_integer(self):
        state = admitted()
        for seq in [0, 1, 3, True, 2.0, "2", None]:
            with self.subTest(seq=seq):
                with self.assertRaises(InvalidTransition):
                    reduce_event(state, "PureStarted", {"step_id": "s0"}, seq)
        for seq in [0, 2, True, 1.0]:
            with self.assertRaises(InvalidTransition):
                reduce_event(None, "RunAdmitted", {
                    "namespace": "team", "run_id": "r1", "definition": definition(), "inputs": {},
                }, seq)

    def test_event_payloads_have_exact_required_fields(self):
        state = admitted()
        for kind, payload in [("PureStarted", {}),
                              ("PureStarted", {"step_id": "s0", "secret": "do-not-echo"}),
                              ("CancelRequested", {"reason": "do-not-echo"}),
                              ("StepSucceeded", {"step_id": "s0"})]:
            with self.subTest(kind=kind, payload=payload):
                with self.assertRaises(ValidationError) as caught:
                    transition(state, kind, **payload)
                self.assertNotIn("do-not-echo", str(caught.exception))
        with self.assertRaises(InvalidTransition):
            transition(state, "UnknownEvent")
        with self.assertRaises(InvalidTransition):
            transition(state, "RunAdmitted", namespace="team", run_id="r1",
                       definition=definition(), inputs={})
        with self.assertRaises(InvalidTransition):
            reduce_event(None, "PureStarted", {"step_id": "s0"}, 1)

    def test_wrong_tool_kinds_and_unstarted_results_are_rejected(self):
        for state, kind, payload in [
            (admitted("effect"), "PureStarted", {"step_id": "s0"}),
            (admitted(), "EffectIntent", {"step_id": "s0", "effect_key": "0" * 64}),
            (admitted(), "StepSucceeded", {"step_id": "s0", "result": 1}),
            (admitted(), "PureStarted", {"step_id": "unknown"}),
        ]:
            with self.subTest(kind=kind):
                with self.assertRaises(InvalidTransition):
                    transition(state, kind, **payload)

    def test_failed_transition_never_mutates_the_predecessor(self):
        state = admitted("effect")
        before = copy.deepcopy(state)
        with self.assertRaises(AgentFabricError):
            transition(state, "EffectIntent", step_id="s0", effect_key="wrong")
        self.assertEqual(state, before)


if __name__ == "__main__":
    unittest.main()
