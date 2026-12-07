"""Offline, exact-match paired evaluation over a declared held-out split."""

from .codec import canonical, clone, digest, identifier
from .errors import ValidationError


def _heldout(fixture):
    fixture = clone(fixture)
    if type(fixture) is not dict or set(fixture) != {"schema_version", "cases"}:
        raise ValidationError("Invalid fixture fields")
    version = fixture["schema_version"]
    if type(version) is not int or version != 1 or type(fixture["cases"]) is not list:
        raise ValidationError("Expected a version 1 case list")

    ids = set()
    inputs = {}
    heldout = []
    for case in fixture["cases"]:
        if type(case) is not dict or set(case) != {"id", "split", "input", "expected"}:
            raise ValidationError("Invalid case fields")
        name = identifier(case["id"], "case ID")
        split = case["split"]
        if name in ids or split not in ("development", "heldout") or case["expected"] is None:
            raise ValidationError("Duplicate ID, invalid split or missing expected outcome")
        ids.add(name)
        key = canonical(case["input"])
        if key in inputs:
            raise ValidationError(f"Repeated input across cases {inputs[key]} and {name}")
        inputs[key] = name
        if split == "heldout":
            heldout.append(case)
    if not heldout:
        raise ValidationError("Fixture requires at least one held-out case")
    return sorted(heldout, key=lambda case: case["id"])


def evaluate(fixture, baseline, candidate, *, seed):
    """Call two trusted pure functions on identical inputs and per-case seeds."""
    if type(seed) is not int:
        raise ValidationError("Seed must be an integer")
    rows = []
    for case in _heldout(fixture):
        case_seed = int(digest([seed, case["id"]])[:13], 16)
        row = {key: case[key] for key in ("id", "input", "expected")}
        row["seed"] = case_seed
        for role, policy in (("baseline", baseline), ("candidate", candidate)):
            outcome = policy(clone(case["input"]), case_seed)
            if outcome is None:
                raise ValidationError(f"Missing {role} outcome for {case['id']}")
            row[role] = {"outcome": clone(outcome),
                         "correct": canonical(outcome) == canonical(case["expected"])}
        rows.append(row)
    baseline_count = sum(row["baseline"]["correct"] for row in rows)
    candidate_count = sum(row["candidate"]["correct"] for row in rows)
    return {"schema_version": 1, "seed": seed, "cases": rows,
            "summary": {"pairs": len(rows), "baseline_correct": baseline_count,
                        "candidate_correct": candidate_count,
                        "delta_correct": candidate_count - baseline_count}}
