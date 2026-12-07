"""Measure three pure sequential steps on a local SQLite runtime.

From a checkout: python -m benchmarks.local_runtime --output /tmp/af-benchmark
Raw samples and summaries are written to new files in the supplied directory.
No network, paid provider, package installation, or third-party library is used.
"""

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import random
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time

from agentfabric import Runtime, ToolRegistry, __version__


ROOT = Path(__file__).resolve().parents[1]
PHASES = ("admission_ns", "execution_ns", "admission_execution_ns", "full_replay_ns",
          "checkpoint_creation_ns", "checkpoint_validated_replay_ns")
DEFINITION = {"schema_version": 1, "name": "local-benchmark", "version": "1", "steps": [
    {"id": "double", "tool": "double", "version": "1", "kind": "pure"},
    {"id": "offset", "tool": "offset", "version": "1", "kind": "pure"},
    {"id": "finish", "tool": "finish", "version": "1", "kind": "pure"},
]}


def _positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _nonnegative(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be a nonnegative integer")
    return number


def _registry():
    registry = ToolRegistry()
    registry.register("double", "1", "pure", lambda ctx: ctx.inputs["value"] * 2)
    registry.register("offset", "1", "pure", lambda ctx: ctx.outputs["double"] + 3)
    registry.register("finish", "1", "pure", lambda ctx: {"answer": ctx.outputs["offset"]})
    return registry


def _git_output(*args):
    try:
        result = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                                check=True, timeout=5)
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _optional_text(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def _storage_metadata(output):
    """Describe the actual output mount without guessing its physical medium."""
    chosen = None
    for line in (_optional_text("/proc/self/mountinfo") or "").splitlines():
        try:
            left, right = line.split(" - ", 1)
            fields, filesystem = left.split(), right.split()
            mount_point = fields[4]
            for encoded, decoded in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"), ("\\134", "\\")):
                mount_point = mount_point.replace(encoded, decoded)
            if output.is_relative_to(Path(mount_point)) and (
                    chosen is None or len(mount_point) > len(chosen["mount_point"])):
                chosen = {"mount_point": mount_point, "filesystem": filesystem[0],
                          "source": filesystem[1], "mount_options": fields[5]}
        except (ValueError, IndexError):
            continue
    return {"output_path": str(output), "mount": chosen,
            "mount_status": "observed" if chosen is not None else "unavailable",
            "physical_storage": "unavailable; mount metadata does not establish device type or synchronization behavior"}


def _metadata(args):
    cpu_model = platform.processor() or None
    cpu_info = _optional_text("/proc/cpuinfo") or ""
    for line in cpu_info.splitlines():
        if line.startswith("model name"):
            cpu_model = line.partition(":")[2].strip()
            break
    try:
        ram = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        ram = None
    try:
        affinity = len(os.sched_getaffinity(0))
    except (OSError, AttributeError):
        affinity = None
    cpu_max = _optional_text("/sys/fs/cgroup/cpu.max")
    quota_cores, quota_status = None, "unavailable"
    if cpu_max is not None:
        try:
            quota, period = cpu_max.split()
            quota_status = "unlimited" if quota == "max" else "limited"
            quota_cores = None if quota == "max" else int(quota) / int(period)
        except (ValueError, ZeroDivisionError):
            quota_status = "unavailable"
    memory_max = _optional_text("/sys/fs/cgroup/memory.max")
    dirty = _git_output("status", "--porcelain")
    clock = time.get_clock_info("perf_counter")
    return {
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "agentfabric_version": __version__,
        "git": {"sha": _git_output("rev-parse", "HEAD"), "dirty": None if dirty is None else bool(dirty)},
        "python": {"version": platform.python_version(), "implementation": platform.python_implementation()},
        "sqlite": sqlite3.sqlite_version,
        "os": {"system": platform.system(), "release": platform.release(), "platform": platform.platform()},
        "cpu": {"model": cpu_model, "logical_count": os.cpu_count(), "architecture": platform.machine(),
                "logical_count_note": "visible logical CPUs, not a CPU allocation guarantee",
                "affinity_logical_count": affinity, "cgroup_cpu_max": cpu_max,
                "quota_cores": quota_cores, "quota_status": quota_status},
        "ram_bytes": ram,
        "ram_note": "memory visible through sysconf; container allocation may differ",
        "cgroup_memory_max": memory_max,
        "cgroup_memory_status": "unavailable" if memory_max is None else "observed",
        "storage": _storage_metadata(args.output.expanduser().resolve()),
        "parameters": {"seed": args.seed, "repetitions": args.repetitions, "runs_per_repetition": args.runs,
                       "warmup_per_repetition": args.warmup, "steps_per_run": 3},
        "clock": {"name": "perf_counter_ns", "monotonic": clock.monotonic,
                  "resolution_seconds": clock.resolution},
        "runtime_dependencies": [],
        "execution": "one local runner, sequential runs, three trusted pure adapters",
        "database_policy": "fresh database per repetition; warmup uses that database; temporary databases removed",
        "cache_policy": "OS and filesystem caches are not flushed or controlled",
    }


def _observed_durability(runtime):
    # Read-only instrumentation of the active connection: synchronous is a
    # connection setting, so querying a separate connection would misreport it.
    connection = runtime._store.connection
    synchronous = connection.execute("PRAGMA synchronous").fetchone()[0]
    return {"journal_mode": connection.execute("PRAGMA journal_mode").fetchone()[0],
            "synchronous": {0: "OFF", 1: "NORMAL", 2: "FULL", 3: "EXTRA"}[synchronous],
            "synchronous_value": synchronous,
            "foreign_keys": bool(connection.execute("PRAGMA foreign_keys").fetchone()[0]),
            "storage_assumption": "local filesystem honoring SQLite synchronization; power loss is not tested"}


def _sample(runtime, namespace, run_id, value):
    sample = {phase: None for phase in PHASES}
    sample.update({"run_id": run_id, "input_value": value, "status": "not_admitted", "error": None})
    phase = "admission_ns"
    started = total_started = time.perf_counter_ns()
    try:
        state = runtime.submit(namespace, run_id, DEFINITION, {"value": value})
        sample[phase] = time.perf_counter_ns() - started
        sample["status"] = state["status"]
        phase = "execution_ns"
        started = time.perf_counter_ns()
        state = runtime.run(namespace, run_id)
        finished = time.perf_counter_ns()
        sample[phase] = finished - started
        sample["admission_execution_ns"] = finished - total_started
        sample["status"] = state["status"]
        phase = "full_replay_ns"
        started = time.perf_counter_ns()
        replayed = runtime.replay(namespace, run_id, use_checkpoint=False)
        sample[phase] = time.perf_counter_ns() - started
        if replayed != state:
            raise RuntimeError("Full replay differs from the execution result")
        phase = "checkpoint_creation_ns"
        started = time.perf_counter_ns()
        runtime.checkpoint(namespace, run_id, at_seq=min(3, state["seq"]))
        sample[phase] = time.perf_counter_ns() - started
        phase = "checkpoint_validated_replay_ns"
        started = time.perf_counter_ns()
        replayed = runtime.replay(namespace, run_id, use_checkpoint=True)
        sample[phase] = time.perf_counter_ns() - started
        if replayed != state:
            raise RuntimeError("Checkpoint-validated replay differs from the execution result")
    except Exception as exc:
        if sample[phase] is None:
            sample[phase] = time.perf_counter_ns() - started
        sample["error"] = {"phase": phase, "type": type(exc).__name__}
    return sample


def _p99_interval(ordered):
    """Equal-tail 95% order-statistic bounds under an iid continuous model.

    For K~Binomial(n, .99), choose ranks l,u satisfying P(K<l)<=.025
    and P(K>=u)<=.025. Missing outer order statistics use support bounds:
    zero for a latency lower bound, and null for an unbounded upper bound.
    """
    n = len(ordered)
    lower_rank, upper_rank, cumulative = 0, n + 1, 0.0
    for k in range(n):
        log_probability = (math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)
                           + k * math.log(0.99) + (n - k) * math.log(0.01))
        cumulative += math.exp(log_probability)
        rank = k + 1
        if cumulative <= 0.025:
            lower_rank = rank
        if upper_rank == n + 1 and cumulative >= 0.975:
            upper_rank = rank
    return [ordered[lower_rank - 1] if lower_rank else 0,
            ordered[upper_rank - 1] if upper_rank <= n else None]


def _timing_summary(values):
    ordered = sorted(values)
    if not ordered:
        return {"sample_count": 0}
    return {"sample_count": len(ordered), "min_ns": ordered[0], "max_ns": ordered[-1],
            "mean_ns": statistics.fmean(ordered), "median_ns": statistics.median(ordered),
            "p95_ns": ordered[math.ceil(0.95 * len(ordered)) - 1],
            "p99_ns": ordered[math.ceil(0.99 * len(ordered)) - 1],
            "p99_ci_95_ns": _p99_interval(ordered)}


def measure(args):
    output = args.output.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any((output / name).exists() for name in ("raw_timings.json", "summary.json")):
        raise FileExistsError("Benchmark refuses to overwrite existing results")
    metadata = _metadata(args)
    samples = []
    with tempfile.TemporaryDirectory(prefix="databases-", dir=output) as temporary:
        for repetition in range(args.repetitions):
            random_source = random.Random(args.seed + repetition)
            namespace = f"bench-{repetition}"
            with Runtime(Path(temporary) / f"runtime-{repetition}.db", _registry()) as runtime:
                durability = _observed_durability(runtime)
                if "durability" in metadata and metadata["durability"] != durability:
                    raise RuntimeError("Durability settings changed between repetitions")
                metadata["durability"] = durability
                for index in range(args.warmup):
                    warmup = _sample(runtime, namespace, f"warmup-{index}", random_source.randrange(1000000))
                    if warmup["status"] != "succeeded" or warmup["error"] is not None:
                        raise RuntimeError("Warmup failed; no valid measurement was produced")
                for index in range(args.runs):
                    sample = _sample(runtime, namespace, f"sample-{index}", random_source.randrange(1000000))
                    sample.update({"repetition": repetition, "index": index})
                    samples.append(sample)
    metadata["finished_utc"] = datetime.now(timezone.utc).isoformat()
    outcomes = {"succeeded": 0, "failed": 0, "uncertain": 0, "unfinished": 0}
    for sample in samples:
        status = sample["status"] if sample["status"] in outcomes else "unfinished"
        outcomes[status] += 1
    timings = {
        phase: _timing_summary([sample[phase] for sample in samples
                                if sample["status"] == "succeeded" and sample["error"] is None
                                and sample[phase] is not None])
        for phase in PHASES
    }
    summary = {
        "schema_version": 1, "metadata": metadata, "sample_count": len(samples),
        "outcomes": outcomes, "measurement_errors": sum(sample["error"] is not None for sample in samples),
        "timings": timings,
        "timing_population": "successful runs with every validation completed; all outcomes retained in raw samples",
        "timing_boundaries": {
            "admission_execution_ns": "submit plus run; excludes opening the database, warmup, checkpoint creation, replay",
            "full_replay_ns": "full history validation and reduction; checkpoints ignored",
            "checkpoint_validated_replay_ns": "validate and reduce checkpoint prefix, compare snapshot, reduce suffix; O(history)",
            "checkpoint_creation_ns": "historical checkpoint at sequence 3; excluded from replay timings",
        },
        "percentile_limits": (
            "Percentiles use nearest-rank samples. p99_ci_95_ns is a distribution-free order-statistic interval "
            "under an iid continuous model; independence and stationarity are not established for local sequential runs. "
            "A null upper limit means this sample size cannot give a finite 95% equal-tail upper bound for p99. "
            "These are descriptive local measurements, not an SLA or evidence of distributed scale."
        ),
        "checkpoint_note": "Prefix validation deliberately remains O(history); no speedup is promised.",
    }
    raw = {"schema_version": 1, "metadata": metadata, "samples": samples}
    for name, value in (("raw_timings.json", raw), ("summary.json", summary)):
        with (output / name).open("x", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, indent=2, allow_nan=False)
            stream.write("\n")
    print(json.dumps({"output": str(output), "sample_count": len(samples), "outcomes": outcomes,
                      "measurement_errors": summary["measurement_errors"]}, sort_keys=True))
    return 0 if outcomes["succeeded"] == len(samples) and summary["measurement_errors"] == 0 else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repetitions", type=_positive, default=3)
    parser.add_argument("--runs", type=_positive, default=100)
    parser.add_argument("--warmup", type=_nonnegative, default=10)
    parser.add_argument("--seed", type=int, default=1729)
    args = parser.parse_args(argv)
    try:
        return measure(args)
    except (OSError, RuntimeError) as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
