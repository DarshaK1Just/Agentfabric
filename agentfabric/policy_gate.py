"""Explicit local pointer for two pinned offline division policies."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile

from .codec import canonical, digest
from .errors import AgentFabricError, ValidationError
from .paired_evaluation import _heldout
from .runtime_evaluation import _definition, evaluate_runtime, policy_version


LIMITS = dict(min_correct_delta=1, max_regressions=0, max_failures=0, max_units_per_role=16)
# Public example operands, including its development case.
DEMO_INPUTS = {"[8,4]", "[4,4]", "[7,2]", "[0,5]"}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValidationError("Duplicate JSON key")
    return obj


def _load(path):
    with path.open("rb") as stream:
        raw = stream.read(1048577)
    if len(raw) > 1048576:
        raise ValidationError("JSON file exceeds 1 MiB")
    value = json.loads(raw, object_pairs_hook=_unique)
    canonical(value)
    return value


def _contract(args):
    fixture = _load(args.fixture)
    heldout = _heldout(fixture)
    if len(heldout) > 64 or any(canonical(case["input"]) in DEMO_INPUTS for case in heldout):
        raise ValidationError("Use at most 64 independent non-demo held-out cases")
    fixture["cases"].sort(key=lambda case: case["id"])
    names = {"baseline": args.baseline, "candidate": args.candidate}
    versions = {role: policy_version(_definition(name)) for role, name in names.items()}
    if versions["baseline"] == versions["candidate"]:
        raise ValidationError("Policies must have distinct versions")
    return dict(schema_version=1, fixture=fixture, fixture_sha256=digest(fixture),
                seed=args.seed, names=names, versions=versions, limits=LIMITS)


def _check(contract, trace):
    if contract["limits"] != LIMITS:
        raise ValidationError("Unsupported pinned thresholds")
    with tempfile.TemporaryDirectory() as tmp:
        actual = evaluate_runtime(contract["fixture"], **contract["names"], seed=contract["seed"],
                                  directory=Path(tmp) / "trial")
    if canonical(actual) != canonical(trace) or actual["fixture_sha256"] != contract["fixture_sha256"]:
        raise ValidationError("Evidence differs from the independently rerun pinned trial")
    regressions = sum(row["baseline"]["status"] == "correct" and row["candidate"]["status"] != "correct"
                      for row in actual["cases"])
    limits = contract["limits"]
    if actual["delta_correct"] < limits["min_correct_delta"] or regressions > limits["max_regressions"]:
        raise ValidationError("Correctness or regression threshold failed")
    for role, result in actual["roles"].items():
        counts = result["counts"]
        if result["version_id"] != contract["versions"][role]:
            raise ValidationError("Policy identity changed")
        if counts["execution_failure"] > limits["max_failures"] or counts["usage_units"] > limits["max_units_per_role"]:
            raise ValidationError("Execution failure or usage threshold exceeded")


def _operate(args):
    if args.command == "init":
        contract = _contract(args)
        # Exclusive reservation protects pre-existing trials and other databases.
        args.db.touch(mode=0o600, exist_ok=False)
    uri = args.db.resolve().as_uri() + ("?mode=ro" if args.command == "show" else "?mode=rw")
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        if args.command != "show":
            db.execute("PRAGMA synchronous=EXTRA")
            db.execute("BEGIN IMMEDIATE")
        if args.command == "init":
            db.execute("CREATE TABLE pointer (id INTEGER PRIMARY KEY CHECK(id=1), contract TEXT NOT NULL,"
                       " pin TEXT NOT NULL, revision INTEGER NOT NULL, active TEXT NOT NULL, evidence TEXT)")
            db.execute("INSERT INTO pointer VALUES (1, ?, ?, 0, ?, NULL)",
                       (canonical(contract, max_bytes=None), digest(contract), contract["versions"]["baseline"]))
        raw, pin, revision, active, evidence = db.execute(
            "SELECT contract,pin,revision,active,evidence FROM pointer WHERE id=1").fetchone()
        contract = json.loads(raw)
        roles = contract["versions"]
        if digest(contract) != pin or active not in roles.values():
            raise ValidationError("Invalid local pointer")
        if args.command in ("activate", "rollback"):
            if args.revision != revision:
                raise ValidationError("Stale revision")
            if args.command == "activate":
                if active != roles["baseline"]:
                    raise ValidationError("Baseline is not active")
                trace = _load(args.trace)
                _check(contract, trace)
                active, evidence = roles["candidate"], digest(trace)
            else:
                if active != roles["candidate"]:
                    raise ValidationError("Candidate is not active")
                active = roles["baseline"]
            revision += 1
            db.execute("UPDATE pointer SET revision=?,active=?,evidence=? WHERE id=1",
                       (revision, active, evidence))
        return dict(revision=revision, active=active, prior=roles["baseline"], candidate=roles["candidate"],
                    contract_sha256=pin, evidence_sha256=evidence)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "show", "activate", "rollback"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--db", type=Path, required=True)
        if name != "show":
            cmd.add_argument("--local-intent", action="store_true", required=True)
        if name == "init":
            cmd.add_argument("--fixture", type=Path, required=True)
            for role in ("baseline", "candidate"):
                cmd.add_argument("--" + role, choices=("forward", "reverse"), required=True)
            cmd.add_argument("--seed", type=int, required=True)
        if name in ("activate", "rollback"):
            cmd.add_argument("--revision", type=int, required=True)
        if name == "activate":
            cmd.add_argument("--trace", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = _operate(args)
    except (AgentFabricError, OSError, sqlite3.Error, ValueError, RecursionError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
