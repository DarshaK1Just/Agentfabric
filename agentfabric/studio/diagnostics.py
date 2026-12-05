"""Opt-in, request-scoped timing for disposable performance diagnosis.

Only stage names, durations, request IDs and status codes are written. No SQL,
credentials, payloads or provider responses are recorded. Normal operation has
no output unless AGENTFABRIC_DIAGNOSTIC_LOG names an absolute local file.
"""

import contextvars
import json
import os
import threading
import time


_PATH = os.environ.get("AGENTFABRIC_DIAGNOSTIC_LOG", "")
_CURRENT = contextvars.ContextVar("agentfabric_diagnostic_probe", default=None)
_WRITE_LOCK = threading.Lock()


class Probe:
    def __init__(self, request_id, path):
        self.request_id = request_id
        self.path = path
        self.started_monotonic_ns = time.monotonic_ns()
        self.started_unix_ns = time.time_ns()
        self._stages = {}
        self._lock = threading.Lock()

    def add(self, stage, duration_ns):
        with self._lock:
            row = self._stages.setdefault(stage, {"count": 0, "total_ns": 0, "max_ns": 0})
            row["count"] += 1
            row["total_ns"] += duration_ns
            row["max_ns"] = max(row["max_ns"], duration_ns)

    def finish(self, status):
        ended_monotonic_ns = time.monotonic_ns()
        ended_unix_ns = time.time_ns()
        with self._lock:
            stages = {key: value.copy() for key, value in self._stages.items()}
        row = {"request_id": self.request_id, "pid": os.getpid(), "status": status,
               "started_unix_ns": self.started_unix_ns,
               "started_monotonic_ns": self.started_monotonic_ns,
               "ended_unix_ns": ended_unix_ns,
               "ended_monotonic_ns": ended_monotonic_ns,
               "duration_ns": ended_monotonic_ns - self.started_monotonic_ns,
               "stages": stages}
        encoded = (json.dumps(row, separators=(",", ":")) + "\n").encode()
        with _WRITE_LOCK:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, encoded)
            finally:
                os.close(fd)


def begin(request_id):
    if not _PATH:
        return None
    if not os.path.isabs(_PATH):
        raise ValueError("AGENTFABRIC_DIAGNOSTIC_LOG must be an absolute path")
    probe = Probe(request_id, _PATH)
    return _CURRENT.set(probe), probe


def end(started, status):
    if started is not None:
        token, probe = started
        try:
            probe.finish(status)
        finally:
            _CURRENT.reset(token)


def record(stage, started_monotonic_ns):
    probe = _CURRENT.get()
    if probe is not None:
        probe.add(stage, time.monotonic_ns() - started_monotonic_ns)


def active():
    return _CURRENT.get() is not None
