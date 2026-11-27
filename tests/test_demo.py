from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def test_demo_shows_crash_recovery_replay_and_validated_result(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "agentfabric.demo", "--db", str(tmp_path / "demo.db")],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "interruption_exit=17" in result.stdout
    assert "recovered_state=running" in result.stdout
    assert "replay_state=succeeded" in result.stdout
    assert "validated_result=success" in result.stdout
