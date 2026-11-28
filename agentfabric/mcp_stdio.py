"""One bounded MCP session per dispatch to a host-configured trusted peer."""

from functools import partial
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import time

from .codec import canonical, identifier
from .errors import ValidationError


VERSION = "2025-06-18"
LIMIT = 65536


class PeerFailure(Exception):
    """The peer failed the local stdio profile."""


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise PeerFailure()
    return obj


def _frame(method, params=None, number=None):
    message = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        message["params"] = params
    if number is not None:
        message["id"] = number
    return (canonical(message) + "\n").encode("ascii")


class _Session:
    def __init__(self, proc, selector, deadline):
        self.proc = proc
        self.selector = selector
        self.deadline = deadline
        self.counts = {proc.stdout: 0, proc.stderr: 0}
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            os.set_blocking(stream.fileno(), False)
        for stream in self.counts:
            selector.register(stream, selectors.EVENT_READ)

    def remaining(self):
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise PeerFailure()
        return seconds

    def exchange(self, data=b"", number=None):
        """Drive both output pipes during writes, reads and final EOF drain."""
        if data:
            self.selector.register(self.proc.stdin, selectors.EVENT_WRITE)
        line = bytearray()
        while self.selector.get_map():
            for event, _ in self.selector.select(self.remaining()):
                stream = event.fileobj
                if stream is self.proc.stdin:
                    data = data[os.write(stream.fileno(), data):]
                    if not data:
                        self.selector.unregister(stream)
                    continue
                chunk = os.read(stream.fileno(), 4096)
                if not chunk:
                    self.selector.unregister(stream)
                    if stream is self.proc.stdout and number is not None:
                        raise PeerFailure()
                    continue
                self.counts[stream] += len(chunk)
                if self.counts[stream] > LIMIT:
                    raise PeerFailure()
                if stream is self.proc.stdout:
                    if number is None or data:
                        raise PeerFailure()
                    line.extend(chunk)
                    if b"\n" in chunk:
                        if line.count(b"\n") != 1 or not line.endswith(b"\n"):
                            raise PeerFailure()
                        obj = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
                        canonical(obj, max_bytes=LIMIT)
                        if (type(obj) is not dict or obj.keys() != {"jsonrpc", "id", "result"}
                                or obj["jsonrpc"] != "2.0" or type(obj["id"]) is not int
                                or obj["id"] != number or type(obj["result"]) is not dict):
                            raise PeerFailure()
                        return obj["result"]
        if number is not None:
            raise PeerFailure()


def _call(argv, name, timeout, args, *, effect_key=None):
    params = {"name": name, "arguments": args}
    if effect_key is not None:
        params["_meta"] = {"agentfabric.local/effectKey": effect_key}
    deadline = time.monotonic() + timeout
    if not hasattr(os, "pidfd_open") or signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
        raise PeerFailure()
    with selectors.DefaultSelector() as selector, subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env={}, cwd="/", start_new_session=True, bufsize=0) as proc:
        try:
            session = _Session(proc, selector, deadline)
            init = session.exchange(_frame("initialize", {
                "protocolVersion": VERSION, "capabilities": {},
                "clientInfo": {"name": "AgentFabric", "version": "1"}}, 1), 1)
            info, caps = init.get("serverInfo"), init.get("capabilities")
            if (init.get("protocolVersion") != VERSION or type(caps) is not dict
                    or type(caps.get("tools")) is not dict or type(info) is not dict
                    or any(type(info.get(k)) is not str for k in ("name", "version"))):
                raise PeerFailure()
            result = session.exchange(_frame("notifications/initialized")
                                      + _frame("tools/call", params, 2), 2)
            content = result.get("content")
            if (result.keys() - {"content", "isError"} or result.get("isError", False) is not False
                    or type(content) is not list or any(
                        type(item) is not dict or item.keys() != {"type", "text"}
                        or item["type"] != "text" or type(item["text"]) is not str
                        for item in content)):
                raise PeerFailure()
            proc.stdin.close()
            session.exchange()
            # Observe exit without reaping. The waitable leader reserves the
            # numeric process-group ID until the final group signal.
            pidfd = os.pidfd_open(proc.pid)
            try:
                selector.register(pidfd, selectors.EVENT_READ)
                if not selector.select(session.remaining()):
                    raise PeerFailure()
            finally:
                os.close(pidfd)
            status = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
            if status.si_code != os.CLD_EXITED or status.si_status != 0:
                raise PeerFailure()
            return {"content": content}
        finally:
            # Verify this is still our waitable child before using the
            # numeric PGID. Hosts must give this supervisor sole wait ownership.
            try:
                os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            except ChildProcessError:
                raise PeerFailure() from None
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            finally:
                proc.wait()


def trusted_stdio(argv, peer_tool, timeout):
    if (type(argv) not in (list, tuple) or not argv or
            any(type(arg) is not str or "\x00" in arg for arg in argv) or not Path(argv[0]).is_absolute()):
        raise ValidationError("Expected a fixed argv with an absolute executable")
    if type(timeout) not in (float, int) or not 0 < timeout <= 30:
        raise ValidationError("Expected a positive timeout of at most 30 seconds")
    return partial(_call, tuple(argv), identifier(peer_tool), timeout)
