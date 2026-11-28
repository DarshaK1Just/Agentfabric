"""Deterministic workflow state reduction; no registry or tool dispatch."""

import copy

from .codec import canonical, clone, digest, identifier, validate_definition
from .errors import InvalidTransition, ValidationError


_TERMINAL = {"succeeded", "failed", "cancelled"}
_PAYLOAD_FIELDS = {
    "RunAdmitted": {"namespace", "run_id", "definition", "inputs"},
    "PureStarted": {"step_id"},
    "EffectIntent": {"step_id", "effect_key"},
    "CapabilityRejected": {"step_id"},
    "PureRecovered": {"step_id"},
    "StepSucceeded": {"step_id", "result"},
    "StepFailed": {"step_id", "error"},
    "EffectUncertain": {"step_id", "error"},
    "EffectResolved": {"step_id", "effect_key", "attempt", "outcome", "result", "evidence"},
    "CancelRequested": set(),
}


def effect_key(state, step_id):
    """Return the stable logical-operation key, independent of attempts."""
    return digest([state["namespace"], state["run_id"], state["definition_hash"], step_id])


def _error(value):
    if type(value) is not dict or set(value) != {"type"}:
        raise ValidationError("Error must contain only its category")
    return {"type": identifier(value["type"], "error category")}


def _evidence(value):
    if type(value) is not dict or set(value) != {"source", "reference"}:
        raise ValidationError("Resolution evidence has invalid fields")
    if any(type(item) is not str or not item.strip() for item in value.values()):
        raise ValidationError("Resolution evidence must contain nonblank strings")
    clone(value)


def _after_success(state):
    if state["cancel_requested"]:
        return "cancelled"
    if all(step["status"] == "succeeded" for step in state["steps"].values()):
        return "succeeded"
    return "running"


def _require(record, status, step_kind=None, expected_kind=None):
    if record["status"] != status or (expected_kind is not None and step_kind != expected_kind):
        raise InvalidTransition("Event is incompatible with the current step state")


def reduce_event(state, kind, payload, seq):
    """Validate and apply one event without mutating either input.

    An admission is sequence 1; all subsequent events advance by exactly one.
    Error messages describe contracts and never interpolate event payloads.
    """
    if type(kind) is not str or kind not in _PAYLOAD_FIELDS:
        raise InvalidTransition("Unknown event type")
    expected_seq = 1 if state is None else state["seq"] + 1
    if type(seq) is not int or seq != expected_seq:
        raise InvalidTransition("Event sequence must advance by exactly one")
    if type(payload) is not dict or set(payload) != _PAYLOAD_FIELDS[kind]:
        raise ValidationError("Event payload has invalid fields")
    canonical(payload, max_bytes=None, max_depth=80)
    if state is None:
        if kind != "RunAdmitted":
            raise InvalidTransition("A run must begin with admission")
        definition = validate_definition(payload["definition"])
        inputs = clone(payload["inputs"])
        return {
            "namespace": identifier(payload["namespace"], "namespace"),
            "run_id": identifier(payload["run_id"], "run ID"),
            "definition": definition,
            "inputs": inputs,
            "definition_hash": digest(definition),
            "input_hash": digest(inputs),
            "status": "pending",
            "cancel_requested": False,
            "seq": seq,
            "steps": {
                step["id"]: {"status": "pending", "attempt": 0,
                             "effect_key": None, "result": None, "error": None}
                for step in definition["steps"]
            },
        }
    if kind == "RunAdmitted":
        raise InvalidTransition("An admitted run cannot be admitted again")
    if state["status"] in _TERMINAL:
        raise InvalidTransition("Terminal runs do not accept further events")
    next_state = copy.deepcopy(state)
    if kind == "CancelRequested":
        if state["cancel_requested"]:
            raise InvalidTransition("Cancellation has already been requested")
        next_state["cancel_requested"] = True
        outstanding = [step for step in next_state["definition"]["steps"]
                       if step["kind"] == "effect"
                       and next_state["steps"][step["id"]]["status"] in ("running", "uncertain")]
        for step in outstanding:
            next_state["steps"][step["id"]]["status"] = "uncertain"
        next_state["status"] = "uncertain" if outstanding else "cancelled"
        next_state["seq"] = seq
        return next_state
    step_id = identifier(payload["step_id"], "step ID")
    definitions = {step["id"]: step for step in state["definition"]["steps"]}
    if step_id not in definitions:
        raise InvalidTransition("Event refers to an unknown step")
    first_incomplete = next((step["id"] for step in state["definition"]["steps"]
                             if state["steps"][step["id"]]["status"] != "succeeded"), None)
    if step_id != first_incomplete:
        raise InvalidTransition("Only the first incomplete step can advance")
    record = next_state["steps"][step_id]
    step_kind = definitions[step_id]["kind"]

    if kind in ("PureStarted", "EffectIntent"):
        expected_kind = "pure" if kind == "PureStarted" else "effect"
        _require(record, "pending", step_kind, expected_kind)
        if state["cancel_requested"]:
            raise InvalidTransition("Cancellation prevents further dispatch")
        if kind == "EffectIntent":
            key = effect_key(state, step_id)
            if payload["effect_key"] != key or record["effect_key"] not in (None, key):
                raise ValidationError("Effect key does not match the committed operation")
            record["effect_key"] = key
        record["status"] = "running"
        record["attempt"] += 1
        record["result"] = None
        record["error"] = None
        next_state["status"] = "running"
    elif kind == "CapabilityRejected":
        _require(record, "pending")
        if state["definition"]["schema_version"] != 2:
            raise InvalidTransition("Rejection requires a governed workflow")
        record["error"] = {"type": "CapabilityRejected"}
        record["status"] = next_state["status"] = "failed"
    elif kind == "PureRecovered":
        _require(record, "running", step_kind, "pure")
        record["status"] = "pending"
        record["result"] = None
        record["error"] = None
        next_state["status"] = "running"
    elif kind == "StepSucceeded":
        _require(record, "running")
        record["result"] = clone(payload["result"])
        record["error"] = None
        record["status"] = "succeeded"
        next_state["status"] = _after_success(next_state)
    elif kind == "StepFailed":
        _require(record, "running", step_kind, "pure")
        record["error"] = _error(payload["error"])
        record["result"] = None
        record["status"] = "failed"
        next_state["status"] = "failed"
    elif kind == "EffectUncertain":
        _require(record, "running", step_kind, "effect")
        record["error"] = _error(payload["error"])
        record["result"] = None
        record["status"] = "uncertain"
        next_state["status"] = "uncertain"
    elif kind == "EffectResolved":
        _require(record, "uncertain", step_kind, "effect")
        if payload["effect_key"] != record["effect_key"] or payload["effect_key"] != effect_key(state, step_id):
            raise ValidationError("Resolution key does not match the pending operation")
        if type(payload["attempt"]) is not int or payload["attempt"] != record["attempt"]:
            raise ValidationError("Resolution does not match the pending effect attempt")
        outcome = payload["outcome"]
        if type(outcome) is not str or outcome not in ("succeeded", "failed", "not_applied"):
            raise ValidationError("Unsupported effect resolution outcome")
        _evidence(payload["evidence"])
        if outcome != "succeeded" and payload["result"] is not None:
            raise ValidationError("Only a successful resolution can contain a result")
        if outcome == "succeeded":
            record["result"] = clone(payload["result"])
            record["error"] = None
            record["status"] = "succeeded"
            next_state["status"] = _after_success(next_state)
        elif outcome == "failed":
            record["result"] = None
            record["error"] = {"type": "ConfirmedEffectFailure"}
            record["status"] = "failed"
            next_state["status"] = "failed"
        else:
            record["result"] = None
            record["error"] = None
            record["status"] = "pending"
            next_state["status"] = "cancelled" if state["cancel_requested"] else "running"
    next_state["seq"] = seq
    return next_state
