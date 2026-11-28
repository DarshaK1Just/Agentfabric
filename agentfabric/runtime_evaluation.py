"""Version 2 paired traces for the offline S01 integer-division workflow."""

import inspect
from pathlib import Path

from .codec import canonical, clone, digest, validate_definition
from .errors import ValidationError
from .paired_evaluation import _heldout
from .runtime import Runtime, ToolRegistry


def _divide(context):
    left, right = context.inputs["value"]
    if type(left) is not int or type(right) is not int:
        raise ValueError("integer operands required")
    if context.args["order"] == "reverse":
        left, right = right, left
    return left // right


def _definition(order):
    if order not in ("forward", "reverse"):
        raise ValidationError("Unrecognized division policy")
    return validate_definition({"schema_version": 1, "name": "division", "version": "1",
                                "steps": [{"id": "quotient", "kind": "pure", "tool": "divide",
                                           "version": "1", "args": {"order": order}}]})


def policy_version(definition):
    return "sha256:" + digest({"workflow": definition, "divide_source": inspect.getsource(_divide)})


def _run_case(path, definition, case, seed, registry):
    key = ("s04", case["id"])
    inputs = {"value": case["input"], "seed": seed}
    with Runtime(path) as runtime:
        runtime.submit(*key, definition, inputs)
    with Runtime(path, registry, existing_only=True) as restarted:
        final = restarted.run(*key)
    with Runtime(path, existing_only=True) as reader:
        state = reader.replay(*key, use_checkpoint=False)
        if state != final or state["inputs"] != inputs:
            raise RuntimeError("Full replay disagrees with the executed case")
        starts = sum(event["kind"] == "PureStarted" for event in reader.events(*key))
    step = state["steps"]["quotient"]
    if state["status"] == "failed":
        status = "execution_failure"
    elif state["status"] == "succeeded":
        status = "correct" if canonical(step["result"]) == canonical(case["expected"]) else "wrong_outcome"
    else:
        raise RuntimeError("Workflow did not reach a terminal outcome")
    return {"input_sha256": state["input_hash"], "outcome": step["result"],
            "error": step["error"], "status": status, "usage_units": starts}


def evaluate_runtime(fixture, *, baseline, candidate, seed, directory):
    """Execute built-in versioned policies and retain both S01 journals for replay."""
    if type(seed) is not int:
        raise ValidationError("Seed must be an integer")
    fixture = clone(fixture)
    cases = _heldout(fixture)
    fixture["cases"].sort(key=lambda case: case["id"])
    definitions = {"baseline": _definition(baseline), "candidate": _definition(candidate)}
    roles = {}
    for role, definition in definitions.items():
        roles[role] = {"version_id": policy_version(definition), "workflow_sha256": digest(definition),
                       "counts": dict(correct=0, wrong_outcome=0, execution_failure=0, usage_units=0)}

    directory = Path(directory)
    directory.mkdir()
    registry = ToolRegistry()
    registry.register("divide", "1", "pure", _divide)
    rows = []
    for case in cases:
        case_seed = int(digest([seed, case["id"]])[:13], 16)
        row = {"id": case["id"], "input": case["input"], "expected": case["expected"], "seed": case_seed}
        for role, definition in definitions.items():
            result = _run_case(directory / f"{role}.db", definition, case, case_seed, registry)
            row[role] = result
            counts = roles[role]["counts"]
            counts[result["status"]] += 1
            counts["usage_units"] += result["usage_units"]
        rows.append(row)
    return {"schema_version": 2, "fixture_sha256": digest(fixture), "roles": roles, "seed": seed,
            "cases": rows, "pairs": len(rows), "usage_unit": "journaled_pure_step_start",
            "monetary_cost": "unmeasured", "delta_correct":
            roles["candidate"]["counts"]["correct"] - roles["baseline"]["counts"]["correct"]}
