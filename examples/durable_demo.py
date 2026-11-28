"""Show deterministic execution and a real crash after an external effect.

Run from a checkout: ``python -m examples.durable_demo``. Pass ``--work-dir``
to retain the two workflow databases and the independent fake-provider ledger.
The provider is deliberately local and fake; its receipt is the reconciliation
evidence. This demonstrates process-crash recovery, not power-loss testing.
"""

import argparse
from contextlib import closing
import json
from pathlib import Path
import selectors
import signal
import sqlite3
import subprocess
import sys
import tempfile

from agentfabric import Runtime, ToolRegistry


ROOT = Path(__file__).resolve().parents[1]


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _definition(name, steps):
    return {"schema_version": 1, "name": name, "version": "1", "steps": steps}


def _step(name, kind="pure"):
    return {"id": name, "tool": name, "version": "1", "kind": kind}


def _initialize_ledger(path):
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=EXTRA")
        with connection:
            connection.execute("CREATE TABLE calls (ordinal INTEGER PRIMARY KEY AUTOINCREMENT, effect_key TEXT NOT NULL)")
            connection.execute(
                "CREATE TABLE effects (ordinal INTEGER PRIMARY KEY AUTOINCREMENT, "
                "effect_key TEXT NOT NULL, receipt_json TEXT NOT NULL)"
            )


def _apply_provider_effect(path, context):
    """Atomically count this provider call and persist a receipt outside Runtime."""
    receipt = {"receipt_id": "receipt-" + context.effect_key[:16],
               "amount": context.inputs["amount"]}
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA synchronous=EXTRA")
        with connection:
            connection.execute("INSERT INTO calls (effect_key) VALUES (?)", (context.effect_key,))
            connection.execute("INSERT INTO effects (effect_key, receipt_json) VALUES (?, ?)",
                               (context.effect_key, json.dumps(receipt, sort_keys=True)))
    return receipt


def _ledger_receipt(path, key):
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute("SELECT receipt_json FROM effects WHERE effect_key=?", (key,)).fetchall()
        effect_count = connection.execute("SELECT COUNT(*) FROM effects").fetchone()[0]
        calls = connection.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
    _require(len(rows) == 1, "Independent provider ledger has missing or duplicate receipts")
    return json.loads(rows[0][0]), effect_count, calls


def _worker(work_dir):
    registry = ToolRegistry()

    def effect(context):
        _apply_provider_effect(work_dir / "provider.db", context)
        # The parent may kill us only after the independent COMMIT completed.
        print(json.dumps({"ledger_committed": True, "effect_key": context.effect_key}), flush=True)
        while True:
            signal.pause()

    registry.register("charge", "1", "effect", effect)
    with Runtime(work_dir / "crash.db", registry) as runtime:
        runtime.submit("demo", "crashed", _definition("receipt", [
            _step("charge", "effect"), _step("finish"),
        ]), {"amount": 17})
        runtime.run("demo", "crashed")
    raise RuntimeError("Worker returned without being killed")


def _kill_after_provider_commit(work_dir):
    child = subprocess.Popen(
        [sys.executable, "-m", "examples.durable_demo", "--worker", "--work-dir", str(work_dir)],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            _require(bool(selector.select(timeout=15)), "Worker did not confirm its provider commit")
        line = child.stdout.readline()
        _require(bool(line), "Worker exited before its provider commit")
        marker = json.loads(line)
        _require(marker.get("ledger_committed") is True, "Invalid provider commit marker")
        child.send_signal(signal.SIGKILL)
        child.wait(timeout=10)
        _require(child.returncode == -signal.SIGKILL, "Worker did not terminate by SIGKILL")
        return marker["effect_key"], child.returncode
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
        child.stdout.close()
        child.stderr.close()


def demonstrate(work_dir):
    work_dir.mkdir(parents=True, exist_ok=True)
    for name in ("normal.db", "crash.db", "provider.db"):
        _require(not (work_dir / name).exists(), "Demo refuses to overwrite existing databases")
    calls = []
    registry = ToolRegistry()

    def double(context):
        calls.append("double")
        return context.inputs["value"] * 2

    def offset(context):
        calls.append("offset")
        return {"answer": context.outputs["double"] + 3}

    registry.register("double", "1", "pure", double)
    registry.register("offset", "1", "pure", offset)
    with Runtime(work_dir / "normal.db", registry) as runtime:
        runtime.submit("demo", "deterministic", _definition("arithmetic", [
            _step("double"), _step("offset"),
        ]), {"value": 7})
        normal = runtime.run("demo", "deterministic")
        _require(normal["status"] == "succeeded", "Deterministic workflow did not succeed")
        _require(normal["steps"]["offset"]["result"] == {"answer": 17}, "Incorrect arithmetic result")
        runtime.checkpoint("demo", "deterministic", at_seq=3)
        before_replay = len(calls)
        _require(runtime.replay("demo", "deterministic", use_checkpoint=False) == normal, "Full replay differs")
        _require(runtime.replay("demo", "deterministic") == normal, "Checkpoint replay differs")
        replay_calls = len(calls) - before_replay

    _initialize_ledger(work_dir / "provider.db")
    marker_key, returncode = _kill_after_provider_commit(work_dir)
    resumed_calls = []
    recovery_registry = ToolRegistry()

    def forbidden_effect(_):
        resumed_calls.append("charge")
        raise RuntimeError("Uncertain effect must not be dispatched again")

    def finish(context):
        resumed_calls.append("finish")
        return {"accepted_receipt": context.outputs["charge"]["receipt_id"]}

    recovery_registry.register("charge", "1", "effect", forbidden_effect)
    recovery_registry.register("finish", "1", "pure", finish)
    with Runtime(work_dir / "crash.db", recovery_registry) as runtime:
        recovered = runtime.run("demo", "crashed")
        _require(recovered["status"] == "uncertain", "Interrupted effect was not made uncertain")
        _require(resumed_calls == [], "Recovery unexpectedly dispatched an adapter")
        key = recovered["steps"]["charge"]["effect_key"]
        _require(key == marker_key, "Recovered effect identity changed")
        receipt, effect_count, provider_calls = _ledger_receipt(work_dir / "provider.db", key)
        _require(receipt["amount"] == recovered["inputs"]["amount"], "Receipt does not match committed input")
        runtime.resolve_effect("demo", "crashed", "charge", key,
                               attempt=recovered["steps"]["charge"]["attempt"], outcome="succeeded", result=receipt,
                               evidence={"source": "independent_sqlite_ledger", "reference": receipt["receipt_id"]})
        final = runtime.run("demo", "crashed")
        _require(final["status"] == "succeeded", "Reconciled suffix did not finish")
        _require(resumed_calls == ["finish"], "Recovery did not execute exactly the unfinished suffix")
        runtime.checkpoint("demo", "crashed", at_seq=4)
        before_replay = len(resumed_calls)
        _require(runtime.replay("demo", "crashed", use_checkpoint=False) == final, "Recovered full replay differs")
        _require(runtime.replay("demo", "crashed") == final, "Recovered checkpoint replay differs")
        replay_calls += len(resumed_calls) - before_replay
        _, effect_count, provider_calls = _ledger_receipt(work_dir / "provider.db", key)
        _require(effect_count == 1 and provider_calls == 1, "Physical effect or provider call was duplicated")
        _require(replay_calls == 0, "Replay called an adapter")

    return {
        "deterministic": {"status": normal["status"], "steps": 2,
                          "result": normal["steps"]["offset"]["result"]},
        "crash": {"worker_returncode": returncode, "recovered_status": recovered["status"],
                  "final_status": final["status"], "effect_count": effect_count,
                  "provider_calls": provider_calls, "resumed_steps": resumed_calls},
        "replay_adapter_calls": replay_calls,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, help="retain demo databases in this directory")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker:
        if args.work_dir is None:
            parser.error("worker requires --work-dir")
        _worker(args.work_dir.resolve())
    if args.work_dir is None:
        with tempfile.TemporaryDirectory(prefix="agentfabric-demo-") as temporary:
            report = demonstrate(Path(temporary))
    else:
        report = demonstrate(args.work_dir.resolve())
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
