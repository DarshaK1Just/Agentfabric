"""Process-failure fixtures with a physically independent, non-deduplicating ledger.

The ledger intentionally has no unique effect-key constraint: an unsafe second
dispatch must produce a second visible physical effect, rather than being hidden
by the test provider. Runtime code is never used to derive the ledger's counts.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import sqlite3
import sys


def record_effect(path, context):
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=EXTRA")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS physical_effects ("
            "ordinal INTEGER PRIMARY KEY AUTOINCREMENT, "
            "namespace TEXT NOT NULL, run_id TEXT NOT NULL, step_id TEXT NOT NULL, "
            "effect_key TEXT NOT NULL, request_json TEXT NOT NULL)"
        )
        request = json.dumps(
            {"inputs": context.inputs, "args": context.args},
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
        cursor = connection.execute(
            "INSERT INTO physical_effects "
            "(namespace,run_id,step_id,effect_key,request_json) VALUES (?,?,?,?,?)",
            (context.namespace, context.run_id, context.step_id,
             context.effect_key, request),
        )
        receipt = cursor.lastrowid
        connection.commit()
        return {"receipt": receipt, "value": context.args.get("value")}
    finally:
        connection.close()


def ledger_rows(path):
    path = Path(path)
    if not path.exists():
        return []
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        connection.row_factory = sqlite3.Row
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE name='physical_effects'"
        ).fetchall()
        if not tables:
            return []
        return [dict(row) for row in connection.execute(
            "SELECT * FROM physical_effects ORDER BY ordinal"
        )]
    finally:
        connection.close()


def boundary(name):
    """Tell the parent exactly where to SIGKILL; no timing-based fault injection."""
    print("BOUNDARY " + name, flush=True)
    while True:
        signal.pause()


def main():
    from agentfabric import Runtime, ToolRegistry

    if len(sys.argv) != 4:
        raise SystemExit("usage: crash_worker.py SCENARIO RUNTIME_DB PROVIDER_DB")
    scenario, database, ledger = sys.argv[1:]

    def effect(context):
        result = record_effect(ledger, context)
        if scenario == "after_provider" and context.step_id == "first":
            boundary(scenario)
        if scenario in ("during_uncertain", "after_uncertain"):
            raise RuntimeError("Simulated lost response after a durable external effect")
        return result

    registry = ToolRegistry()
    registry.register("ledger", "1", "effect", effect)
    registry.register("pure", "1", "pure", lambda context: {"value": "pure-result"})
    first_kind = "pure" if scenario == "after_pure_started" else "effect"
    definition = {
        "schema_version": 1, "name": "crash-acceptance", "version": "1", "steps": [
            {"id": "first", "tool": "pure" if first_kind == "pure" else "ledger",
             "version": "1", "kind": first_kind, "args": {"value": "first"}},
            {"id": "suffix", "tool": "ledger", "version": "1", "kind": "effect",
             "args": {"value": "suffix"}},
        ],
    }
    with Runtime(database, registry) as runtime:
        transaction_boundaries = {
            "during_admission": "RunAdmitted",
            "during_intent": "EffectIntent",
            "during_outcome": "StepSucceeded",
            "during_uncertain": "EffectUncertain",
        }
        if scenario in transaction_boundaries:
            # This temporary trigger is a test fixture on the real connection.
            # The actual event INSERT has executed, but its transaction has not
            # committed or updated the projection when the parent sends SIGKILL.
            kind = transaction_boundaries[scenario]
            runtime._store.connection.create_function(
                "acceptance_boundary", 0, lambda: boundary(scenario)
            )
            runtime._store.connection.execute(
                "CREATE TEMP TRIGGER acceptance_pause AFTER INSERT ON events "
                f"WHEN NEW.kind='{kind}' BEGIN SELECT acceptance_boundary(); END"
            )

        runtime.submit("team", "run", definition, {"case": "crash"})
        if scenario == "hold_owner":
            boundary(scenario)

        original_append = runtime._store.append
        after_commit = {
            "after_intent": "EffectIntent",
            "after_outcome": "StepSucceeded",
            "after_uncertain": "EffectUncertain",
            "after_pure_started": "PureStarted",
        }

        def append(namespace, run_id, expected_seq, kind, payload):
            if scenario == "before_intent" and kind == "EffectIntent":
                boundary(scenario)
            state = original_append(namespace, run_id, expected_seq, kind, payload)
            if kind == after_commit.get(scenario):
                boundary(scenario)
            return state

        runtime._store.append = append
        runtime.run("team", "run")
    raise SystemExit("Requested crash boundary was not reached: " + scenario)


if __name__ == "__main__":
    # Direct script execution starts with tests/ on sys.path, not the repo root.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    main()
