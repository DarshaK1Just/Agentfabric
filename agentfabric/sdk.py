"""Ingestion SDK: send *observed* execution events to AgentFabric Studio.

Standard library only. Studio records what the agent reports; it cannot replay or control an external
agent and never presents these runs as governed or verified.

    client = StudioClient("http://127.0.0.1:8787", token)          # an ingest-scoped token
    with client.execution("ticket-17", agent="support-bot", revision="v3") as run:
        run.tool_call("lookup_order", {"order_id": "A1"})
        run.tool_result("lookup_order", {"status": "shipped"})

By default every event is sent immediately. For low overhead use a buffered client:

    client = StudioClient(url, token, buffered=True)               # background batching
    ...
    client.close()                                                 # flush before the process exits
    client.stats()                                                 # {"sent":…, "dropped":…, "pending":…, …}

Guarantees and limits (all explicit):
* Every event has a stable ``event_id``; resending after a lost response is idempotent.
* The buffer is bounded. When it is full the *oldest* events are dropped and counted; the next event that
  does get through carries ``sdk_telemetry_loss`` so Studio shows that data is missing.
* Payload keys matching ``redact_keys`` are replaced **before** transmission, in addition to server-side redaction.
* A buffered client never raises into your agent: delivery failures are retried and reported in ``stats()``.
"""

import json
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone

DEFAULT_REDACT = r"(authorization|api[_-]?key|password|passwd|secret|token|credential|cookie)"
REDACTED = "[REDACTED]"


class StudioError(Exception):
    def __init__(self, code, status=None):
        super().__init__(code)
        self.code, self.status = code, status


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _scrub(value, pattern, depth=0):
    if depth > 12:
        return REDACTED
    if isinstance(value, dict):
        return {k: (REDACTED if isinstance(k, str) and pattern.search(k) else _scrub(v, pattern, depth + 1))
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v, pattern, depth + 1) for v in value]
    return value


class StudioClient:
    def __init__(self, base_url, token, *, timeout=10.0, retries=4, buffered=False, max_buffer=1000,
                 batch_size=50, flush_interval=1.0, redact_keys=DEFAULT_REDACT):
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout, self.retries = timeout, retries
        self._pattern = re.compile(redact_keys, re.I)
        self._buffered = buffered
        self._max_buffer, self._batch_size, self._interval = max_buffer, batch_size, flush_interval
        self._queue = deque()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._closed = False
        self._inflight = 0  # events taken off the queue but not yet delivered or requeued
        self._stats = {"sent": 0, "dropped": 0, "failed_batches": 0, "reported_loss": 0}
        self._thread = None
        if buffered:
            self._thread = threading.Thread(target=self._run, name="agentfabric-sdk", daemon=True)
            self._thread.start()

    # ------------------------------------------------------------------ transport
    def _post(self, events):
        body = json.dumps({"events": events}).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/v1/ingest/events", data=body, method="POST",
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read())

    def send(self, events):
        """Send a batch now, retrying transient failures. Raises ``StudioError`` when it cannot be delivered."""
        events = [self._prepare(e) for e in events]
        last = None
        for attempt in range(self.retries + 1):
            try:
                result = self._post(events)
                self._stats["sent"] += len(events)
                return result
            except urllib.error.HTTPError as exc:
                if exc.code < 500:  # a client error will not improve on retry
                    try:
                        code = json.loads(exc.read())["error"]["code"]
                    except Exception:
                        code = "http_error"
                    raise StudioError(code, exc.code) from None
                last = StudioError("server_error", exc.code)
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                last = StudioError(type(exc).__name__)
            time.sleep(min(0.2 * 2 ** attempt, 2.0))
        raise last

    def _prepare(self, event):
        event = dict(event)
        event["payload"] = _scrub(event.get("payload") or {}, self._pattern)
        return event

    # ------------------------------------------------------------------ buffering
    def submit(self, event):
        """Deliver one event: immediately, or via the bounded background buffer."""
        if not self._buffered:
            return self.send([event])
        with self._lock:
            if len(self._queue) >= self._max_buffer:
                self._queue.popleft()  # keep the newest data; the loss is counted and reported
                self._stats["dropped"] += 1
            self._queue.append(event)
            if len(self._queue) >= self._batch_size:
                self._wake.set()
        return None

    def _take(self):
        with self._lock:
            batch = [self._queue.popleft() for _ in range(min(self._batch_size, len(self._queue)))]
            self._inflight += len(batch)
            unreported = self._stats["dropped"] - self._stats["reported_loss"]
        if batch and unreported > 0:
            batch[0] = {**batch[0], "payload": {**(batch[0].get("payload") or {}), "sdk_telemetry_loss": unreported}}
        return batch, unreported

    def _requeue(self, batch):
        with self._lock:
            for event in reversed(batch):
                if len(self._queue) >= self._max_buffer:
                    self._stats["dropped"] += 1
                else:
                    self._queue.appendleft(event)

    def _flush_once(self):
        batch, unreported = self._take()
        if not batch:
            return False
        try:
            self.send(batch)
            with self._lock:
                self._stats["reported_loss"] += unreported
                self._inflight -= len(batch)
            return True
        except StudioError as exc:
            self._stats["failed_batches"] += 1
            if exc.status is not None and exc.status < 500:
                with self._lock:
                    self._stats["dropped"] += len(batch)  # a rejected batch will never be accepted; count it
                    self._inflight -= len(batch)
            else:
                self._requeue(batch)
                with self._lock:
                    self._inflight -= len(batch)
            return False

    def _run(self):
        while not self._closed:
            self._wake.wait(self._interval)
            self._wake.clear()
            while self._flush_once():
                pass

    def flush(self, timeout=10.0):
        """Block until the buffer is empty or ``timeout`` passes. Returns True when everything was delivered."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if not self._queue and self._inflight == 0:
                    return True
            self._wake.set()
            time.sleep(0.05)
        return False

    def close(self, timeout=10.0):
        delivered = self.flush(timeout) if self._buffered else True
        self._closed = True
        self._wake.set()
        return delivered

    def stats(self):
        with self._lock:
            return {**self._stats, "pending": len(self._queue) + self._inflight}

    # ------------------------------------------------------------------ API
    def execution(self, external_id, *, agent, revision=None):
        return Execution(self, external_id, agent, revision)


class Execution:
    def __init__(self, client, external_id, agent, revision):
        self.client, self.external_id, self.agent, self.revision = client, external_id, agent, revision
        self._n = 0
        self._started = False
        self._finished = False
        self._lock = threading.Lock()  # tool calls may be reported from several threads

    def _emit(self, kind, payload, event_id=None):
        with self._lock:
            self._n += 1
            event = {"execution_id": self.external_id, "event_id": event_id or f"{self.external_id}:{self._n}",
                     "kind": kind, "occurred_at": _now(), "agent": self.agent, "payload": payload}
            if self.revision:
                event["revision"] = self.revision
            return self.client.submit(event)

    def start(self, **payload):
        self._started = True
        return self._emit("execution_started", payload)

    def tool_call(self, name, args=None):
        return self._emit("tool_call", {"tool": name, "args": args or {}})

    def tool_result(self, name, result=None):
        return self._emit("tool_result", {"tool": name, "result": result})

    def approval(self, tool, approved=True, by=None):
        """Record that a person or policy approved (or refused) a tool call. Approvals are agent-reported."""
        return self._emit("approval", {"tool": tool, "approved": bool(approved), "by": by})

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
