"""Isolated execution of customer reproduction harnesses.

Customer code NEVER runs in the API or worker process. The only supported isolation backend is a
locked-down container:

    --network none          deny-by-default network
    --read-only             read-only root filesystem (writable tmpfs /tmp only, noexec)
    --cap-drop ALL, --security-opt no-new-privileges, non-root uid
    --memory / --pids-limit / --cpus / wall-clock timeout, bounded output
    harness + fixtures mounted read-only; no environment, no credentials, no host paths

Trust model. The harness is the customer's own code and shares its process and output streams with the trusted
entry point, so anything *it* prints is untrusted. What the platform asserts about isolation therefore comes from
the HOST: after each run the controller reads ``docker inspect`` and records an attestation of the real container
configuration (network none, read-only root, capabilities dropped, limits, read-only mounts, no Docker socket).
A run whose attestation fails is never trusted. In-container probes are kept only as supplementary evidence.

Containers are labelled, capped host-wide, and reaped by deadline, so a crashed controller or worker cannot leave
untracked containers running.

This is disabled unless ``AGENTFABRIC_RUNNER=docker``. A worker that can start containers can control the host's
Docker daemon, so enable it only on a dedicated host or a worker you are prepared to trust with that access; do not
mount the Docker socket into a shared application container.
"""

import fcntl
import json
import os
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

MARK = "AF_RESULT:"
DEFAULT_IMAGE = "agentfabric-runner:1"
LABEL = "agentfabric.runner=1"
REAP_GRACE_S = 10.0


class SandboxUnavailable(Exception):
    """The isolated runner cannot be used; the message says exactly what is missing."""


class SandboxBusy(TimeoutError):
    """The host-wide concurrency cap is reached. Transient: the job is retried, not failed."""


@dataclass(frozen=True)
class Limits:
    memory_mb: int = 128
    cpus: float = 0.5
    pids: int = 32
    timeout_s: float = 20.0
    tmpfs_mb: int = 16
    output_bytes: int = 65536


@dataclass
class SandboxResult:
    exit_code: int | None
    timed_out: bool
    oom_killed: bool
    output_truncated: bool
    stdout_tail: str
    stderr_tail: str
    payload: dict | None
    duration_ms: int
    isolation: dict = field(default_factory=dict)
    attestation: dict = field(default_factory=lambda: {"attested": False, "checks": {}})


class DisabledSandbox:
    mode = "disabled"

    def available(self):
        return False, ("isolated runner is disabled on this deployment (set AGENTFABRIC_RUNNER=docker on a worker "
                       "with Docker access and build the image with scripts/build-runner-image.sh)")

    def run(self, *_args, **_kwargs):
        raise SandboxUnavailable(self.available()[1])

    def reap(self):
        return 0


def attest(info, limits, image, image_id=None):
    """Facts about the container read from the Docker daemon (the host), not reported by the harness.

    ``image_id`` is the immutable image identity the controller resolved before creating the container; the daemon's own
    record of the container's image (``.Image``) must equal it, so a retagged or swapped image cannot pass as the pinned one."""
    host, config = info.get("HostConfig", {}), info.get("Config", {})
    mounts = info.get("Mounts") or []
    checks = {
        "network_none": host.get("NetworkMode") == "none",
        "read_only_rootfs": host.get("ReadonlyRootfs") is True,
        "capabilities_dropped": "ALL" in (host.get("CapDrop") or []),
        "no_new_privileges": any("no-new-privileges" in o for o in (host.get("SecurityOpt") or [])),
        "not_privileged": host.get("Privileged") is False,
        "memory_limit": host.get("Memory") == limits.memory_mb * 1024 * 1024,
        "pids_limit": host.get("PidsLimit") == limits.pids,
        "unprivileged_user": config.get("User") == "65534:65534",
        "mounts_read_only": all(not m.get("RW", True) for m in mounts if m.get("Type") == "bind"),
        "no_docker_socket": all("docker.sock" not in str(m.get("Source", "")) for m in mounts),
        "expected_image": config.get("Image") == image,
        "image_identity": image_id is not None and info.get("Image") == image_id,
    }
    return {"attested": all(checks.values()), "checks": checks}


class DockerSandbox:
    mode = "docker"
    reap_grace_s = REAP_GRACE_S

    SELF_TEST_TTL_S = 600.0
    _SELF_TESTS = {}  # (docker, image id) -> (when, result), shared by every instance in the process
    CANARY = "def run(ctx):\n    return {'canary': True}\n"

    def __init__(self, image=DEFAULT_IMAGE, docker="docker", max_concurrent=4, lock_dir=None, pinned_id=None):
        self.image, self.docker, self.max_concurrent = image, docker, max_concurrent
        self.pinned_id = pinned_id or None
        self.image_id = None  # the immutable identity containers are created FROM (never the mutable tag)
        self.lock_path = Path(lock_dir or tempfile.gettempdir()) / "agentfabric-runner.lock"
        self._checked_at, self._status = 0.0, (False, "not checked")
        self._self_test = (False, "not tested")
        self._in_self_test = False

    # ---------------------------------------------------------------- availability and housekeeping
    def available(self):
        if time.time() - self._checked_at < 15:
            return self._status
        try:
            probe = subprocess.run([self.docker, "image", "inspect", "-f", "{{.Id}}", self.image], capture_output=True,
                                   text=True, timeout=15)
            if probe.returncode != 0:
                self.image_id, self._status = None, (False, f"runner image {self.image} is not built (run scripts/build-runner-image.sh)")
            elif self.pinned_id and probe.stdout.strip() != self.pinned_id:
                self.image_id = None
                self._status = (False, "the runner image does not match the pinned image identity (it was rebuilt or replaced)")
            else:
                self.image_id = probe.stdout.strip()
                self._status = self._verified_isolation()
        except (OSError, subprocess.SubprocessError):
            self.image_id, self._status = None, (False, "Docker is not available to this worker")
        self._checked_at = time.time()
        return self._status

    def _verified_isolation(self):
        """Arbitrary customer code is enabled only after a canary run proves, from the HOST's view of the container,
        that every isolation property holds. Re-proved every SELF_TEST_TTL_S seconds and whenever the image identity changes."""
        if self._in_self_test:
            return True, "self-test in progress"
        cached = self._SELF_TESTS.get((self.docker, self.image_id))
        if cached and time.time() - cached[0] < self.SELF_TEST_TTL_S and cached[1][0]:
            return cached[1]  # only SUCCESS is cached: a failed boundary is re-tested every time it is asked about
        self._in_self_test = True
        try:
            result = self.run(self.CANARY, {"tool_responses": []}, Limits(memory_mb=64, pids=16, timeout_s=15.0, cpus=0.5))
            failed = sorted(k for k, v in result.attestation["checks"].items() if not v)
            if failed or result.exit_code != 0 or result.payload is None:
                self._self_test = (False, "isolation self-test failed: " + (", ".join(failed) or "the canary did not complete"))
            else:
                self._self_test = (True, "ok")
        except (SandboxUnavailable, SandboxBusy, OSError, subprocess.SubprocessError) as exc:
            self._self_test = (False, f"isolation self-test could not run: {type(exc).__name__}")
        finally:
            self._in_self_test = False
        if self._self_test[0]:
            self._SELF_TESTS[(self.docker, self.image_id)] = (time.time(), self._self_test)
        return self._self_test

    def _labelled(self):
        out = subprocess.run([self.docker, "ps", "-a", "--filter", f"label={LABEL}", "--format", "{{.Names}}|{{.State}}"],
                             capture_output=True, text=True, timeout=20).stdout
        return [tuple(line.split("|", 1)) for line in out.splitlines() if "|" in line]

    def reap(self):
        """Remove runner containers whose deadline has passed (e.g. the controller or worker died mid-run)."""
        removed = 0
        for name, _state in self._labelled():
            out = subprocess.run([self.docker, "inspect", "-f", '{{index .Config.Labels "agentfabric.deadline"}}', name],
                                 capture_output=True, text=True, timeout=15).stdout.strip()
            try:
                expired = float(out) < time.time()
            except ValueError:
                expired = True  # labelled by us but no usable deadline: do not leave it running
            if expired:
                subprocess.run([self.docker, "rm", "-f", name], capture_output=True, timeout=30)
                removed += 1
        return removed

    # ---------------------------------------------------------------- execution
    def _create_args(self, name, workdir, limits, deadline):
        return [
            self.docker, "create", "--name", name, "--pull", "never", "--network", "none", "--read-only",
            "--label", LABEL, "--label", f"agentfabric.deadline={deadline}",
            "--tmpfs", f"/tmp:rw,noexec,nosuid,nodev,size={limits.tmpfs_mb}m",
            "--memory", f"{limits.memory_mb}m", "--memory-swap", f"{limits.memory_mb}m",
            "--cpus", str(limits.cpus), "--pids-limit", str(limits.pids),
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534",
            "--log-driver", "none", "--stop-timeout", "1", "--ulimit", "nofile=64:64", "--ulimit", "fsize=1048576",
            "-v", f"{workdir}:/work:ro", self.image_id or self.image,
        ]

    def _create_under_cap(self, name, workdir, limits):
        """Check the host-wide cap and create the container atomically (file lock shared by all workers)."""
        with open(self.lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                live = [n for n, state in self._labelled() if state in ("running", "created")]
                if len(live) >= self.max_concurrent:
                    raise SandboxBusy(f"{len(live)} isolated runs are already active (limit {self.max_concurrent})")
                deadline = time.time() + limits.timeout_s + self.reap_grace_s
                made = subprocess.run(self._create_args(name, workdir, limits, deadline), capture_output=True, timeout=30)
                if made.returncode != 0:
                    raise OSError("docker create failed: " + made.stderr.decode("utf-8", "replace")[:200])
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def run(self, harness_code, fixtures, limits=Limits()):
        if not self._in_self_test:
            ok, reason = self.available()
            if not ok:
                raise SandboxUnavailable(reason)
        if not self.image_id:
            raise SandboxUnavailable("the runner image identity is not resolved")
        self.reap()
        name = f"afrun-{uuid.uuid4().hex[:12]}"
        started = time.time()
        with tempfile.TemporaryDirectory(prefix="afrun-") as tmp:
            os.chmod(tmp, 0o755)  # the unprivileged container user must be able to read the mount
            for filename, content in (("harness.py", harness_code), ("fixtures.json", json.dumps(fixtures))):
                path = os.path.join(tmp, filename)
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(content)
                os.chmod(path, 0o644)
            self._create_under_cap(name, tmp, limits)
            proc = subprocess.Popen([self.docker, "start", "-a", name], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            buffers = {"out": bytearray(), "err": bytearray()}
            flags = {"truncated": False, "total": 0, "flood": False}

            def drain(stream, key):
                # Draining never stops and never kills: a stalled reader makes the container (and the
                # kill command) block on a full pipe. The main thread owns termination.
                for chunk in iter(lambda: stream.read(65536), b""):
                    flags["total"] += len(chunk)
                    room = limits.output_bytes - len(buffers[key])
                    if room > 0:
                        buffers[key] += chunk[:room]
                    if len(chunk) > max(room, 0):
                        flags["truncated"] = True
                    if flags["total"] > 8_000_000:
                        flags["flood"] = True

            threads = [threading.Thread(target=drain, args=(proc.stdout, "out"), daemon=True),
                       threading.Thread(target=drain, args=(proc.stderr, "err"), daemon=True)]
            [t.start() for t in threads]
            timed_out = False
            info = {}
            try:
                deadline = time.time() + limits.timeout_s
                while proc.poll() is None:
                    if flags["flood"] or time.time() > deadline:
                        timed_out = not flags["flood"]
                        self._terminate(name, proc)
                        break
                    time.sleep(0.05)
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    self._terminate(name, proc)
                [t.join(timeout=5) for t in threads]
                info = self._inspect(name)
            finally:
                self._remove(name)
                if proc.poll() is None:
                    proc.kill()
                for stream in (proc.stdout, proc.stderr):
                    stream.close()
        stdout = buffers["out"].decode("utf-8", "replace")
        payload = None
        for line in reversed(stdout.splitlines()):
            if line.startswith(MARK):
                try:
                    payload = json.loads(line[len(MARK):])
                except (ValueError, RecursionError):  # hostile output: malformed, or nested deep enough to exhaust the parser
                    payload = None
                break
        state = info.get("State", {})
        return SandboxResult(
            exit_code=state.get("ExitCode", proc.returncode), timed_out=timed_out, oom_killed=state.get("OOMKilled", False),
            output_truncated=flags["truncated"], stdout_tail=stdout[-2000:],
            stderr_tail=buffers["err"].decode("utf-8", "replace")[-2000:], payload=payload,
            duration_ms=int((time.time() - started) * 1000), attestation=attest(info, limits, self.image_id, self.image_id),
            isolation={"backend": "docker", "image": self.image, "image_id": self.image_id, "network": "none", "read_only_rootfs": True,
                       "capabilities": "none", "no_new_privileges": True, "user": "65534", "memory_mb": limits.memory_mb,
                       "pids": limits.pids, "cpus": limits.cpus, "timeout_s": limits.timeout_s,
                       "mounts": "harness and fixtures read-only", "environment": "empty"})

    def _terminate(self, name, proc):
        """Stop the container, escalating: kill, then forced removal, then the local client process."""
        for command in ([self.docker, "kill", name], [self.docker, "rm", "-f", name]):
            try:
                subprocess.run(command, capture_output=True, timeout=10)
                return
            except (subprocess.TimeoutExpired, OSError):
                continue
        proc.kill()

    def _inspect(self, name):
        try:
            out = subprocess.run([self.docker, "inspect", name], capture_output=True, text=True, timeout=15).stdout
            return json.loads(out)[0]
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            return {}

    def _remove(self, name):
        for _ in range(3):
            try:
                subprocess.run([self.docker, "rm", "-f", name], capture_output=True, timeout=20)
                return
            except (subprocess.TimeoutExpired, OSError):
                continue


_SANDBOXES = {}


def get_sandbox(settings, workspace_id=None):
    """One sandbox object per configuration, so its availability and self-test results are cached across calls."""
    if settings.runner == "go":
        from .go_bridge import GoAvailability
        return GoAvailability(settings, workspace_id)
    if settings.runner == "docker":
        key = (settings.runner_image, settings.runner_image_id, settings.runner_max_concurrent, str(settings.data_dir))
        if key not in _SANDBOXES:
            _SANDBOXES[key] = DockerSandbox(settings.runner_image, max_concurrent=settings.runner_max_concurrent,
                                            lock_dir=settings.data_dir if settings.data_dir.exists() else None,
                                            pinned_id=settings.runner_image_id)
        return _SANDBOXES[key]
    return DisabledSandbox()
