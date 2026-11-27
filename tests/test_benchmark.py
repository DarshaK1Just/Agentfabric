from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


def test_benchmark_emits_reproducible_measurement_schema(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "benchmarks/s01_runtime.py",
            "--db",
            str(tmp_path / "benchmark.db"),
            "--samples",
            "3",
            "--warmup",
            "1",
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    measurement = json.loads(result.stdout)
    assert measurement["workload"]["samples"] == 3
    assert measurement["latency_ms"]["execution"]["p99"] >= 0
    assert measurement["database_bytes"]["runtime"] > 0
    assert measurement["database_bytes"]["events"] > 0
    assert measurement["throughput"]["event_persistence_per_second"] > 0
    assert measurement["commit_sha"]
