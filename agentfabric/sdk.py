"""Minimal ingestion SDK: send *observed* execution events to AgentFabric Studio.

Standard library only. Studio records what the agent reports; it cannot replay or
control an external agent and never presents these runs as governed or verified.

    client = StudioClient("http://127.0.0.1:3000/api/af", token)   # an ingest-scoped token
    with client.execution("ticket-17", agent="support-bot", revision="v3") as run:
        run.tool_call("lookup_order", {"order_id": "A1"})
        run.tool_result("lookup_order", {"status": "shipped"})
        run.finish("succeeded")

Every event has a stable ``event_id`` so a retry after a lost response is
idempotent. Never put secrets in payloads; Studio redacts obvious ones anyway.
"""

import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone


class StudioError(Exception):
    def __init__(self, code, status=None):
        super().__init__(code)
        self.code, self.status = code, status


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class StudioClient:
    def __init__(self, base_url, token, *, timeout=10.0, retries=4):
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout = timeout
        self.retries = retries

    def send(self, events):
        body = json.dumps({"events": events}).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/v1/ingest/events", data=body, method="POST",
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"})
        last = None
        for attempt in range(self.retries + 1):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return json.loads(response.read())
            except urllib.error.HTTPError as exc:
                if exc.code < 500:  # a client error will not improve on retry
                    try:
                        code = json.loads(exc.read())["error"]["code"]
                    except Exception:
                        code = "http_error"
                    raise StudioError(code, exc.code) from None
                last = StudioError("server_error", exc.code)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                last = StudioError(type(exc).__name__)
            time.sleep(min(0.2 * 2 ** attempt, 2.0))
        raise last

    def execution(self, external_id, *, agent, revision=None):
        return Execution(self, external_id, agent, revision)


class Execution:
    def __init__(self, client, external_id, agent, revision):
        self.client, self.external_id, self.agent, self.revision = client, external_id, agent, revision
        self._n = 0
        self._started = False
        self._finished = False

    def _emit(self, kind, payload, event_id=None):
        self._n += 1
        event = {"execution_id": self.external_id, "event_id": event_id or f"{self.external_id}:{self._n}",
                 "kind": kind, "occurred_at": _now(), "agent": self.agent, "payload": payload}
        if self.revision:
            event["revision"] = self.revision
        return self.client.send([event])

    def start(self, **payload):
        self._started = True
        return self._emit("execution_started", payload)

    def tool_call(self, name, args=None):
        return self._emit("tool_call", {"tool": name, "args": args or {}})

    def tool_result(self, name, result=None):
        return self._emit("tool_result", {"tool": name, "result": result})

    def error(self, error_type, message=""):
        return self._emit("error", {"type": error_type, "message": message[:500]})

    def finish(self, status="succeeded", **payload):
        self._finished = True
        return self._emit("execution_finished", {"status": status, **payload})

    def __enter__(self):
        if not self._started:
            self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        if not self._finished:
            if exc is not None:
                self.error(exc_type.__name__, str(exc))
            self.finish("failed" if exc is not None else "succeeded")
        return False
