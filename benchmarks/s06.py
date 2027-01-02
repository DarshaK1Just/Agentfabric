"""Bounded POSIX local benchmark. Run python -m benchmarks.s06 --help."""

import argparse
from collections import Counter
import json
import math
import multiprocessing
from pathlib import Path
import random
import resource
import time

from agentfabric import Runtime, ToolRegistry
from benchmarks.local_runtime import DEFINITION, _metadata, _observed_durability, _registry
from examples.durable_demo import (
    _apply_provider_effect, _initialize_ledger, _kill_after_provider_commit, _ledger_receipt,
)


def write(path, value):
    with path.open("x") as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")


def workload(shard, runs, seed):
    rng = random.Random(seed + shard)
    return [(f"s{shard}-{i}", rng.randrange(1000000)) for i in range(runs)]


def worker(directory, shard, runs, seed, burst, capacity):
    """Submit one burst, reject overflow, then drain before the next burst."""
    items = workload(shard, runs, seed)
    with Runtime(directory / f"{shard}.db", _registry()) as runtime, (
        directory / f"{shard}.jsonl"
    ).open("x", buffering=1) as raw:
        write(directory / f"{shard}-durability.json", _observed_durability(runtime))
        for start in range(0, runs, burst):
            pending = []
            for offset, (key, value) in enumerate(items[start:start + burst]):
                if offset >= capacity:
                    print(json.dumps(dict(id=key, value=value, status="rejected")), file=raw)
                    continue
                begin = time.perf_counter_ns()
                runtime.submit("stress", key, DEFINITION, {"value": value})
                pending.append((key, value, begin))
            for key, value, begin in pending:
                state = runtime.run("stress", key)
                elapsed = time.perf_counter_ns() - begin
                if state["steps"]["finish"]["result"] != {"answer": value * 2 + 3}:
                    raise ValueError(f"incorrect result for {key}")
                print(json.dumps(dict(id=key, value=value, status=state["status"],
                                      latency_ns=elapsed)), file=raw)
    usage = resource.getrusage(resource.RUSAGE_SELF)
    write(directory / f"{shard}-usage.json", dict(user_cpu_s=usage.ru_utime,
          system_cpu_s=usage.ru_stime, maxrss_native_units=usage.ru_maxrss))


def recover(directory, key):
    ledger = directory / "provider.db"
    registry = ToolRegistry()
    registry.register("charge", "1", "effect", lambda ctx: _apply_provider_effect(ledger, ctx))
    registry.register("finish", "1", "pure", lambda ctx: ctx.outputs["charge"]["receipt_id"])
    with Runtime(directory / "crash.db", registry) as runtime:
        state = runtime.run("demo", "crashed")
        write(directory / "uncertain.json", state)
        charge = state["steps"]["charge"]
        if state["status"] != "uncertain" or charge["effect_key"] != key:
            raise ValueError("missing uncertain effect")
        receipt, effects, calls = _ledger_receipt(ledger, key)
        if (effects, calls, receipt["amount"]) != (1, 1, state["inputs"]["amount"]):
            raise ValueError("ledger mismatch")
        runtime.resolve_effect("demo", "crashed", "charge", key, attempt=charge["attempt"],
                               outcome="succeeded", result=receipt, evidence={
                                   "source": "fixture_ledger", "reference": receipt["receipt_id"]})
        final = runtime.run("demo", "crashed")
        _, effects, calls = _ledger_receipt(ledger, key)
        if final["status"] != "succeeded" or (effects, calls) != (1, 1):
            raise ValueError("recovery mismatch")
        write(directory / "recovery.json", dict(status=final["status"], effects=effects, calls=calls))


def supervise(jobs, timeout):
    children = []
    deadline = time.monotonic() + timeout
    timed_out = False
    try:
        for target, args in jobs:
            child = multiprocessing.get_context("spawn").Process(target=target, args=args)
            child.start()
            children.append(child)
        for child in children:
            child.join(max(0, deadline - time.monotonic()))
            if child.is_alive():
                timed_out = True
                break
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
        for child in children:
            child.join()
    return dict(timed_out=timed_out, exits=[p.exitcode for p in children])


def summarize(args, elapsed):
    expected = {}
    for shard in range(args.shards):
        for i, (key, value) in enumerate(workload(shard, args.runs, args.seed)):
            status = "succeeded" if i % args.burst < args.capacity else "rejected"
            expected[key] = (shard, value, status)
    seen = set()
    counts = Counter()
    errors = []
    times = []
    for shard in range(args.shards):
        path = args.output / f"{shard}.jsonl"
        if not path.exists():
            continue
        with path.open() as stream:
            for line_no, line in enumerate(stream, 1):
                try:
                    row = json.loads(line)
                    key, status = row["id"], row["status"]
                    if key in seen or expected.get(key) != (shard, row["value"], status):
                        raise ValueError("duplicate, unexpected or mismatched record")
                    if status == "succeeded":
                        latency = row["latency_ns"]
                        if type(latency) is not int or latency < 0:
                            raise ValueError("invalid latency")
                        times.append(latency)
                    seen.add(key)
                    counts[status] += 1
                except (KeyError, TypeError, ValueError) as exc:
                    errors.append(f"{path.name}:{line_no}: {exc}")
    times.sort()
    return dict(expected=len(expected), missing=len(expected) - len(seen), errors=errors,
                succeeded=counts["succeeded"], rejected=counts["rejected"],
                reconciled=len(expected) == len(seen) and not errors,
                elapsed_s=elapsed, successes_per_second=len(times) / elapsed,
                p50_ns=times[math.ceil(.50 * len(times))-1] if times else None,
                p95_ns=times[math.ceil(.95 * len(times))-1] if times else None)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new evidence directory")
    parser.add_argument("--seed", type=int, default=1729)
    for name, default, low, high in (("shards", 2, 1, 8), ("runs", 12, 0, 1000),
                                      ("burst", 4, 1, 64), ("capacity", 2, 1, 64),
                                      ("timeout", 60, 1, 300)):
        parser.add_argument("--" + name, type=int, default=default, metavar=f"{low}..{high}")
    args = parser.parse_args(argv)
    if not (1 <= args.shards <= 8 and 0 <= args.runs <= 1000 and
            1 <= args.capacity <= args.burst <= 64 and 1 <= args.timeout <= 300):
        parser.error("invalid bounds or capacity exceeds burst")
    args.output.mkdir(parents=True)
    # The runtime benchmark's metadata collector also describes its own workload; replace those fields.
    meta = _metadata(argparse.Namespace(**vars(args), repetitions=1, warmup=0))
    meta.update(parameters={k:v for k,v in vars(args).items() if k != "output"},
                execution="local sharded single-owner SQLite, one serial executor per shard",
                database_policy="fresh retained SQLite store per shard",
                timing="success latency includes admission and queue wait through completion; "
                       "wall throughput includes process launch and cleanup, excludes chaos",
                resources="per-shard lifetime CPU and peak RSS (Linux KiB, macOS bytes); "
                          "no aggregate peak memory or in-flight production measurement")
    write(args.output / "metadata.json", meta)
    started = time.monotonic()
    processes = supervise([(worker, (args.output, s, args.runs, args.seed, args.burst,
                                     args.capacity)) for s in range(args.shards)], args.timeout)
    summary = summarize(args, time.monotonic() - started)
    summary["processes"] = processes
    write(args.output / "stress.json", summary)
    if not summary["reconciled"] or processes["timed_out"] or any(processes["exits"]):
        return 1
    _initialize_ledger(args.output / "provider.db")
    key, code = _kill_after_provider_commit(args.output)
    write(args.output / "kill.json", dict(effect_key=key, exitcode=code))
    restarted = supervise([(recover, (args.output, key))], args.timeout)
    write(args.output / "restart.json", restarted)
    print(json.dumps(dict(stress=summary, restart=restarted)))
    return int(restarted["timed_out"] or any(restarted["exits"]))


if __name__ == "__main__":
    raise SystemExit(main())
