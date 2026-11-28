"""Run three synthetic S01 workflows and verify their durable outcomes."""

import argparse
import json
from pathlib import Path
import re
import tempfile

from agentfabric import Runtime, ToolRegistry


class InvalidEvidence(ValueError):
    """A record falls outside the reference schema."""


class ReviewRequired(ValueError):
    """The assessment contains an unresolved finding."""


def label(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", value)


def minor_units(value):
    return type(value) is int and abs(value) <= 10**9


def records(inputs, validators):
    """Accept up to 64 rows, keyed by immutable synthetic observation ID."""
    if type(inputs) is not dict or set(inputs) != {"rows"}:
        raise InvalidEvidence()
    rows = inputs["rows"]
    if type(rows) is not list or not 1 <= len(rows) <= 64:
        raise InvalidEvidence()
    seen = {}
    for row in rows:
        if type(row) is not list or len(row) != len(validators) + 1:
            raise InvalidEvidence()
        key, *values = row
        if not label(key) or not all(check(value) for check, value in zip(validators, values)):
            raise InvalidEvidence()
        if key in seen and seen[key] != values:
            raise InvalidEvidence()
        seen[key] = values
    return seen


def triage(context):
    tests = records(context.inputs, [lambda value: value in ("pass", "fail")])
    return {"failed_tests": sorted(key for key, (status,) in tests.items() if status == "fail")}


def attribute(context):
    observations = records(context.inputs, [label, lambda value: value in ("metric", "log")])
    sources = {}
    for service, source in observations.values():
        sources.setdefault(service, set()).add(source)
    return {"corroborated": sorted(service for service, kinds in sources.items() if len(kinds) == 2)}


def reconcile(context):
    entries = records(context.inputs, [label, lambda value: value in ("book", "statement"), minor_units])
    accounts = {}
    for account, side, amount in entries.values():
        totals = accounts.setdefault(account, {})
        totals[side] = totals.get(side, 0) + amount
    differences = {}
    for account, totals in accounts.items():
        delta = totals.get("book", 0) - totals.get("statement", 0)
        if delta or len(totals) != 2:
            differences[account] = {"delta": delta, "missing": sorted({"book", "statement"} - totals.keys())}
    return {"differences": differences}


WORKLOADS = {"triage": triage, "attribute": attribute, "reconcile": reconcile}


def decide(context):
    report = context.outputs["assess"]
    if "corroborated" in report:
        acceptable = len(report["corroborated"]) == 1
    else:
        acceptable = not next(iter(report.values()))
    if not acceptable:
        raise ReviewRequired()
    return "accepted"


# Hand-written expectations, independent of the handlers. Each valid case
# includes a second delivery of its first observation.
CASES = {
    "triage": [
        ([["unit", "pass"], ["api", "pass"]], {"failed_tests": []}, True),
        ([["unit", "pass"], ["api", "fail"]], {"failed_tests": ["api"]}, False),
    ],
    "attribute": [
        ([["a", "cart", "metric"], ["b", "cart", "log"], ["c", "auth", "log"]],
         {"corroborated": ["cart"]}, True),
        ([["a", "cart", "metric"], ["b", "auth", "log"]], {"corroborated": []}, False),
    ],
    "reconcile": [
        ([["a", "cash", "book", 125], ["b", "cash", "book", -25], ["c", "cash", "statement", 100]],
         {"differences": {}}, True),
        ([["a", "cash", "book", 125], ["b", "cash", "statement", 100]],
         {"differences": {"cash": {"delta": 25, "missing": []}}}, False),
    ],
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def demonstrate(directory):
    directory.mkdir(parents=True, exist_ok=True)
    db = directory / "reference.db"
    db.touch(exist_ok=False)
    registry = ToolRegistry()
    registry.register("decide", "1", "pure", decide)
    states = {}
    for name, handler in WORKLOADS.items():
        registry.register(name, "1", "pure", handler)
        definition = {"name": name, "version": "1", "schema_version": 1, "steps": [
            {"id": step, "tool": tool, "version": "1", "kind": "pure"}
            for step, tool in (("assess", name), ("decide", "decide"))
        ]}
        with Runtime(db, registry) as runtime:
            for rows, expected, accepted in CASES[name]:
                run = name + ("-accepted" if accepted else "-review")
                inputs = {"rows": rows + [rows[0]]}
                runtime.submit("s05", run, definition, inputs)
                state = runtime.run("s05", run)
                require(state["steps"]["assess"]["result"] == expected, run + " assessment")
                require(state["status"] == ("succeeded" if accepted else "failed"), run + " outcome")
                decision = state["steps"]["decide"]
                if accepted:
                    require(decision["result"] == "accepted", run + " acceptance")
                else:
                    require(decision["error"] == {"type": "ReviewRequired"}, run + " failure")
                events = runtime.events("s05", run)
                runtime.submit("s05", run, definition, inputs)
                require(runtime.run("s05", run) == state and runtime.events("s05", run) == events,
                        run + " duplicate submission")
                runtime.checkpoint("s05", run, at_seq=3)
                states[run] = state
    with Runtime(db, existing_only=True) as runtime:
        for run, expected in states.items():
            for checkpoint in (True, False):
                require(runtime.replay("s05", run, use_checkpoint=checkpoint) == expected, run + " replay")
    return {run: {"status": state["status"], "assessment": state["steps"]["assess"]["result"]}
            for run, state in states.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, help="retain reference.db in this directory")
    args = parser.parse_args()
    if args.work_dir:
        report = demonstrate(args.work_dir)
    else:
        with tempfile.TemporaryDirectory() as directory:
            report = demonstrate(Path(directory))
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
