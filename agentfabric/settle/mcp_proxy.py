"""Puts ``settle`` in front of any MCP server that speaks over stdio, with no change to the agent or the server.

    python -m agentfabric.settle --db debts.db --debt refund=order_id -- python shop_server.py

Calls to ``refund`` are settled once per ``order_id``, across every agent and restart that shares ``debts.db``. All other messages pass
through. The key travels in ``params._meta["agentfabric.local/effectKey"]``. Name a tool in ``--dedupes`` only if its server honours that
key; otherwise each debt is sent at most once and a lost reply is reported as unsure.

The proof here is the server's reply. A server that answers "ok" without doing anything is believed; use ``Settler`` with ``find`` to
read the result back.
"""

import json
from queue import Empty, Queue
import subprocess
import sys
import threading

from . import CONFLICT, DONE, Lost, Refused, UNSURE

KEY = "agentfabric.local/effectKey"
NEVER_RAN = (-32700, -32600, -32601, -32602)       # JSON-RPC: could not be parsed, or no such method or arguments


class Proxy:
    def __init__(self, settler, debts, argv, *, dedupes=(), timeout=60.0, client_in=None, client_out=None):
        unknown = set(dedupes) - set(debts)
        if unknown:
            raise ValueError("--dedupes names tools without --debt: " + ", ".join(sorted(unknown)))
        self.settler, self.debts, self.dedupes, self.timeout = settler, debts, set(dedupes), timeout
        self.client_in, self.client_out = client_in or sys.stdin.buffer, client_out or sys.stdout.buffer
        self._server = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self._waiting, self._count, self._gone = {}, 0, False
        self._lock, self._to_client, self._to_server = threading.Lock(), threading.Lock(), threading.Lock()

    def run(self):
        """Serve until the client closes its side. Returns the server's exit code."""
        reader = threading.Thread(target=self._from_server, daemon=True)
        reader.start()
        jobs = []
        for line in self.client_in:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self._answer({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            if type(message) is not dict:       # a batch could carry a call past the check below
                self._answer({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Send one message per line"}})
                continue
            params = message.get("params")
            if message.get("method") == "tools/call" and type(params) is dict and type(params.get("name")) is str and params["name"] in self.debts:
                if "id" not in message:
                    continue                    # a call nobody waits for could never be reported
                jobs.append(threading.Thread(target=self._settle, args=(message,), daemon=True))
                jobs[-1].start()
                jobs = [j for j in jobs if j.is_alive()]
            else:
                self._send(message)
        for job in jobs:
            job.join(self.timeout + 5)
        self._server.stdin.close()
        try:
            return self._server.wait(5)
        except subprocess.TimeoutExpired:
            self._server.kill()
            return self._server.wait()

    # ---- plumbing

    def _send(self, message):
        """Written out again from the parsed form, so the server cannot read a line differently from the check."""
        try:
            with self._to_server:
                self._server.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
                self._server.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def _answer(self, message):
        with self._to_client:
            self.client_out.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
            self.client_out.flush()

    def _from_server(self):
        for line in self._server.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            own = message.get("id") if type(message) is dict and "method" not in message else None
            if type(own) is str and own.startswith("agentfabric-"):
                with self._lock:
                    waiter = self._waiting.pop(own, None)
                if waiter:                      # a reply after the timeout has nobody waiting
                    waiter.put(message)
                continue
            self._answer(message)
        with self._lock:
            self._gone, waiters = True, list(self._waiting.values())
            self._waiting.clear()
        for waiter in waiters:
            waiter.put(None)

    def _ask(self, message, key):
        waiter = Queue()
        with self._lock:
            if self._gone:
                raise Lost
            self._count += 1
            own = f"agentfabric-{self._count}"
            self._waiting[own] = waiter
        params = message["params"]
        meta = params.get("_meta") if type(params.get("_meta")) is dict else {}
        self._send({**message, "id": own, "params": {**params, "_meta": {**meta, KEY: key}}})
        try:
            reply = waiter.get(timeout=self.timeout)
        except Empty:
            with self._lock:
                self._waiting.pop(own, None)
            raise Lost from None
        if reply is None:
            raise Lost
        if "error" in reply:
            error = reply["error"] if type(reply["error"]) is dict else {}
            if error.get("code") in NEVER_RAN:
                raise Refused(error.get("message", "rejected"))
            raise Lost                          # any other error may have come after the action
        result = reply.get("result")
        if type(result) is not dict or result.get("isError"):
            raise Lost
        return result

    def _settle(self, message):
        name, arguments = message["params"]["name"], message["params"].get("arguments") or {}
        try:
            missing = [f for f in self.debts[name] if type(arguments) is not dict or arguments.get(f) in (None, "")]
            if missing:
                raise ValueError("Not sent: missing " + ", ".join(missing))
            debt = [name, {f: arguments[f] for f in self.debts[name]}]
            out = self.settler.settle(debt, arguments, lambda key: self._ask(message, key), provider_dedupes=name in self.dedupes)
        except Exception as exc:                # the agent must always get an answer
            result = _text(str(exc) if isinstance(exc, ValueError) else f"Not confirmed: {type(exc).__name__}", True)
        else:
            if out.status == DONE:
                result = out.record if type(out.record) is dict else _text("Settled earlier.", False)
                if out.detail and type(result.get("content")) is list:
                    result = {**result, "content": result["content"] + [{"type": "text", "text": out.detail}]}
            else:
                result = _text({UNSURE: "UNSURE. ", CONFLICT: "NOT SENT. "}.get(out.status, "REFUSED. ") + out.detail, True)
        self._answer({"jsonrpc": "2.0", "id": message["id"], "result": result})


def _text(text, failed):
    return {"content": [{"type": "text", "text": text}], "isError": failed}
