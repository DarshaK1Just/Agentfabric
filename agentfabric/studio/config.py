"""Environment-driven settings. No secret has a default value."""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    lease_seconds: float = 45.0
    poll_interval: float = 0.25
    max_attempts: int = 3
    max_body_bytes: int = 262144
    worker_stale_seconds: float = 15.0

    @property
    def control_db(self):
        return self.data_dir / "studio.db"

    @property
    def runs_dir(self):
        return self.data_dir / "runs"


def load_settings(env=None):
    env = os.environ if env is None else env
    data_dir = Path(env.get("AGENTFABRIC_DATA_DIR", "./.agentfabric-data")).expanduser().resolve()
    return Settings(
        data_dir=data_dir,
        lease_seconds=float(env.get("AGENTFABRIC_LEASE_SECONDS", "45")),
        poll_interval=float(env.get("AGENTFABRIC_POLL_INTERVAL", "0.25")),
        max_attempts=int(env.get("AGENTFABRIC_MAX_ATTEMPTS", "3")),
        max_body_bytes=int(env.get("AGENTFABRIC_MAX_BODY_BYTES", "262144")),
    )
