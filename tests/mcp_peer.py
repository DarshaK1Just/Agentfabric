"""Explicit local fixture for the AgentFabric stdio profile."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

mode, log = sys.argv[1:]
def record(value):
    with Path(log).open("a") as out:
        print(json.dumps(value), file=out)

def reply(number, result):
    print(json.dumps({"jsonrpc": "2.0", "id": number, "result": result}), flush=True)

record(os.getpid())
init = json.loads(input())
assert init["method"] == "initialize" and init["params"]["protocolVersion"] == "2025-06-18"
reply(init["id"], {"protocolVersion": "bad" if mode == "version" else "2025-06-18",
                   "capabilities": {"tools": {}}, "serverInfo": {"name": "fixture", "version": "1"}})
assert json.loads(input())["method"] == "notifications/initialized"
call = json.loads(input())
assert call["method"] == "tools/call" and call["params"]["name"] == "fixed"
record(call["params"])
if mode == "helper":
    # The helper inherits this open file description. A subsequent exclusive
    # lock can succeed only after both processes have released their copies.
    with open(log + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        subprocess.Popen(["/usr/bin/sleep", "3"], pass_fds=(lock.fileno(),),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        reply(call["id"], {"content": []})
        sys.stdin.read()
elif mode == "timeout":
    time.sleep(60)
elif mode == "interrupt":
    sys.exit(3)
elif mode == "malformed":
    print("private-diagnostic")
elif mode == "stderr":
    print("x" * 70000, file=sys.stderr)
    reply(call["id"], {"content": []})
elif mode == "stdout":
    reply(call["id"], {"content": [{"type": "text", "text": "x" * 70000}]})
elif mode == "bad-content":
    reply(call["id"], {"content": [{"type": "text", "text": 42}]})
else:
    reply(True if mode == "id" else call["id"],
          {"content": [{"type": "text", "text": "ok"}], "isError": mode == "error"})
