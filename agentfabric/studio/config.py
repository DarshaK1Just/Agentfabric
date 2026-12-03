"""Environment-driven settings. No secret has a default value.

``AGENTFABRIC_ENV`` selects ``development`` (default) or ``production``. Production refuses to start
with settings that are only acceptable on a laptop, so a misconfigured deployment fails at boot
instead of running quietly with weak defaults.
"""

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

ENVIRONMENTS = ("development", "production")


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    lease_seconds: float = 45.0
    poll_interval: float = 0.25
    max_poll_interval: float = 1.0
    max_attempts: int = 3
    max_body_bytes: int = 262144
    max_active_jobs: int = 500
    worker_stale_seconds: float = 15.0
    environment: str = "development"
    build: str = "dev"
    data_dir_explicit: bool = False
    store_content: bool = False
    go_runners: str = field(default="{}", repr=False)
    runner: str = "disabled"
    runner_image: str = "agentfabric-runner:1"
    runner_image_id: str = ""
    runner_timeout: float = 20.0
    runner_max_concurrent: int = 4
    database_url: str = ""
    artifact_store: str = ""
    rate_limits: str = ""
    quotas: str = ""
    secret_keys: str = ""
    shared_provider_credentials: bool = False
    connector_allow_private: bool = False  # local development and tests only: lets connectors reach loopback/private hosts
    rate_limit_mode: str = "process"
    dispatch_quiescence_seconds: float = 300.0
    execution_secret: str = ""
    default_deadline_seconds: int = 3600
    max_deadline_seconds: int = 86400
    allow_unbounded_execution: bool = False
    max_artifact_bytes: int = 64 * 1024 * 1024

    @property
    def control_db(self):
        """A PostgreSQL URL when ``AGENTFABRIC_DATABASE_URL`` is set, otherwise the SQLite file."""
        return self.database_url or self.data_dir / "studio.db"

    @property
    def runs_dir(self):
        return self.data_dir / "runs"

    @property
    def production(self):
        return self.environment == "production"


def load_settings(env=None):
    env = os.environ if env is None else env
    environment = env.get("AGENTFABRIC_ENV", "development").strip().lower()
    if environment not in ENVIRONMENTS:
        raise ValueError(f"AGENTFABRIC_ENV must be one of {ENVIRONMENTS}, got {environment!r}")
    explicit = "AGENTFABRIC_DATA_DIR" in env and bool(env["AGENTFABRIC_DATA_DIR"].strip())
    data_dir = Path(env.get("AGENTFABRIC_DATA_DIR", "./.agentfabric-data")).expanduser().resolve()
    return Settings(
        data_dir=data_dir,
        lease_seconds=float(env.get("AGENTFABRIC_LEASE_SECONDS", "45")),
        poll_interval=float(env.get("AGENTFABRIC_POLL_INTERVAL", "0.25")),
        max_poll_interval=float(env.get("AGENTFABRIC_MAX_POLL_INTERVAL", "1.0")),
        max_attempts=int(env.get("AGENTFABRIC_MAX_ATTEMPTS", "3")),
        max_body_bytes=int(env.get("AGENTFABRIC_MAX_BODY_BYTES", "262144")),
        max_active_jobs=int(env.get("AGENTFABRIC_MAX_ACTIVE_JOBS", "500")),
        environment=environment,
        build=env.get("AGENTFABRIC_BUILD_SHA", "dev")[:40] or "dev",
        data_dir_explicit=explicit,
        store_content=env.get("AGENTFABRIC_STORE_CONTENT", "0") == "1",
        go_runners=env.get("AGENTFABRIC_GO_RUNNERS", "{}"),
        runner=env.get("AGENTFABRIC_RUNNER", "disabled").strip().lower(),
        runner_image=env.get("AGENTFABRIC_RUNNER_IMAGE", "agentfabric-runner:1").strip(),
        runner_image_id=env.get("AGENTFABRIC_RUNNER_IMAGE_ID", "").strip(),
        runner_timeout=float(env.get("AGENTFABRIC_RUNNER_TIMEOUT", "20")),
        runner_max_concurrent=int(env.get("AGENTFABRIC_RUNNER_MAX_CONCURRENT", "4")),
        database_url=env.get("AGENTFABRIC_DATABASE_URL", "").strip(),
        artifact_store=env.get("AGENTFABRIC_ARTIFACT_STORE", "").strip(),
        rate_limits=env.get("AGENTFABRIC_RATE_LIMITS", "").strip(),
        quotas=env.get("AGENTFABRIC_QUOTAS", "").strip(),
        secret_keys=env.get("AGENTFABRIC_SECRET_KEYS", "").strip(),
        default_deadline_seconds=int(env.get("AGENTFABRIC_DEFAULT_DEADLINE_SECONDS", "3600")),
        max_deadline_seconds=int(env.get("AGENTFABRIC_MAX_DEADLINE_SECONDS", "86400")),
        allow_unbounded_execution=env.get("AGENTFABRIC_ALLOW_UNBOUNDED_EXECUTION", "0") == "1",
        execution_secret=env.get("AGENTFABRIC_EXECUTION_SECRET", "").strip(),
        max_artifact_bytes=int(env.get("AGENTFABRIC_MAX_ARTIFACT_BYTES", str(64 * 1024 * 1024))),
        dispatch_quiescence_seconds=float(env.get("AGENTFABRIC_DISPATCH_QUIESCENCE_SECONDS", "300")),
        rate_limit_mode=env.get("AGENTFABRIC_RATE_LIMIT_MODE", "process").strip().lower(),
        shared_provider_credentials=env.get("AGENTFABRIC_SHARED_PROVIDER_CREDENTIALS", "0") == "1",
        connector_allow_private=env.get("AGENTFABRIC_CONNECTOR_ALLOW_PRIVATE", "0") == "1",
    )


def production_problems(settings):
    """Reasons this configuration is unsafe for production (empty list when acceptable)."""
    problems = []
    if not settings.production:
        return problems
    if not settings.data_dir_explicit:
        problems.append("AGENTFABRIC_DATA_DIR must be set explicitly (the default is a working-directory path)")
    if settings.database_url:
        from urllib.parse import parse_qs, urlparse
        parsed = urlparse(settings.database_url)
        sslmode = parse_qs(parsed.query).get("sslmode", [""])[0]
        if parsed.hostname not in ("localhost", "127.0.0.1", "::1") and sslmode not in ("require", "verify-ca", "verify-full"):
            problems.append("a remote AGENTFABRIC_DATABASE_URL must set sslmode=require (or verify-ca / verify-full)")
    if str(settings.data_dir).startswith(("/tmp", "/var/tmp")):
        problems.append("the data directory must not be in a temporary location")
    if settings.max_body_bytes > 1_048_576:
        problems.append("AGENTFABRIC_MAX_BODY_BYTES must not exceed 1 MiB")
    if settings.lease_seconds < 10:
        problems.append("AGENTFABRIC_LEASE_SECONDS must be at least 10 in production")
    if settings.max_attempts < 1 or settings.max_attempts > 10:
        problems.append("AGENTFABRIC_MAX_ATTEMPTS must be between 1 and 10")
    if settings.runner not in ("disabled", "docker", "go"):
        problems.append("AGENTFABRIC_RUNNER must be 'disabled', 'docker' or 'go'")
    if settings.allow_unbounded_execution:
        problems.append("AGENTFABRIC_ALLOW_UNBOUNDED_EXECUTION is for local development only: hosted runners must have a deadline")
    if settings.execution_secret and len(settings.execution_secret) < 32:
        problems.append("AGENTFABRIC_EXECUTION_SECRET must be at least 32 characters")
    if settings.rate_limit_mode not in ("process", "shared"):
        problems.append("AGENTFABRIC_RATE_LIMIT_MODE must be 'process' or 'shared'")
    if settings.shared_provider_credentials:
        problems.append("AGENTFABRIC_SHARED_PROVIDER_CREDENTIALS lets every workspace use one deployment-wide provider key and every ledger; "
                        "store a credential per workspace instead")
    if settings.runner == "docker" and not re.fullmatch(r"sha256:[0-9a-f]{64}", settings.runner_image_id):
        problems.append("AGENTFABRIC_RUNNER_IMAGE_ID must pin the runner image as sha256:<64 hex> "
                        "(docker image inspect -f '{{.Id}}' <image>); a mutable tag is not an identity")
    if sys.version_info < (3, 11):
        problems.append("Python 3.11 or newer is required")
    return problems
