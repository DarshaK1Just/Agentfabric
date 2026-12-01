"""Trusted entry point baked into the runner image.

Loads a customer harness from /work/harness.py (mounted read-only) and runs ``run(ctx)`` against
RECORDED tool responses. The harness never receives credentials or network access: the container
is started with ``--network none``, a read-only root filesystem, no capabilities and hard limits.

Before the harness is imported this script probes what the sandbox really enforces and reports it, so
the control plane records observed isolation rather than only the flags it asked for.
The harness is the customer's own code: a result is exactly as trustworthy as the harness is.
"""
import importlib.util
import json
import os
import re
import signal
import socket
import sys

MARK = "AF_RESULT:"
NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,60}$")


class RecordedCallMissing(Exception):
    """The harness called a tool for which no response was recorded."""


class Tools:
    """Substitutes recorded external tool responses; nothing here can reach a real system."""

    def __init__(self, recorded):
        self._recorded = list(recorded)
        self._used = set()
        self.calls = []

    def call(self, name, **args):
        for index, record in enumerate(self._recorded):
            if index in self._used or record.get("tool") != name:
                continue
            if record.get("args") and record["args"] != args:
                continue  # when arguments were recorded they must match
            self._used.add(index)
            self.calls.append({"tool": name, "args": args})
            error = record.get("error")
            if error:
                kind = error.get("type") if NAME.match(str(error.get("type", ""))) else "RecordedToolError"
                raise type(kind, (Exception,), {})(str(error.get("message", ""))[:500])
            return record.get("result")
        raise RecordedCallMissing(f"no recorded response for {name}({', '.join(sorted(args))})")


class Context:
    def __init__(self, fixtures):
        self.fixtures = fixtures
        self.tools = Tools(fixtures.get("tool_responses", []))


def probe():
    out = {"uid": os.getuid()}
    sock = socket.socket()
    sock.settimeout(1.5)
    try:
        sock.connect(("93.184.216.34", 80))
        out["network_blocked"] = False
    except OSError:
        out["network_blocked"] = True
    finally:
        sock.close()
    for key, path in (("rootfs_writable", "/opt/af/.probe"), ("workdir_writable", "/work/.probe")):
        try:
            open(path, "w").close()
            out[key] = True
        except OSError:
            out[key] = False
    return out


def main():
    probes = probe()
    with open("/work/fixtures.json", encoding="utf-8") as handle:
        fixtures = json.load(handle)
    ctx = Context(fixtures)
    try:
        spec = importlib.util.spec_from_file_location("harness", "/work/harness.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        result = module.run(ctx)
        outcome = {"status": "completed", "result": result}
    except BaseException as exc:  # a raised exception IS the failure condition being reproduced
        outcome = {"status": "error", "error_type": type(exc).__name__, "error_message": str(exc)[:500]}
    payload = {"probes": probes, "outcome": outcome, "tool_calls": ctx.tools.calls[:200]}
    text = json.dumps(payload, default=str)
    if len(text) > 60000:
        payload["outcome"] = {"status": "error", "error_type": "ResultTooLarge", "error_message": "result exceeded 60 KB"}
        text = json.dumps(payload, default=str)
    # The harness shares this process and its stdout, so it could try to print a forged result later (atexit hook,
    # a leftover thread, or a child process). Kill every other process of this user first, write the trusted
    # result, and exit immediately so nothing can write after it. If the harness manages to kill us instead, there
    # is no trusted result and the run is reported inconclusive, never successful.
    try:
        os.kill(-1, signal.SIGKILL)
    except OSError:
        pass
    sys.stdout.write("\n" + MARK + text + "\n")
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
