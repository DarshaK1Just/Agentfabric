"""Bounded rate limits and per-workspace resource quotas.

Rate limits are token buckets held IN PROCESS: each API instance enforces its own budget, so N instances admit up to N times
the configured rate. That is a deliberate trade (no database write on the hot path); put a shared limiter in front of the
fleet if a global cap is needed. Memory is bounded: idle buckets are evicted when the table is full.

Failed authentication is limited per client address BEFORE the key is evaluated, so a guessing client is throttled rather
than served an unbounded number of verdicts. Behind a reverse proxy the address is the proxy's; configure the proxy to
limit per client, or accept that all clients share one budget.

Quotas cap what one workspace can accumulate (rows per resource and sealed-bundle bytes) so a tenant cannot exhaust the
shared database or store.
"""
import threading
import time

DEFAULT_RATES = {"read": 600, "write": 120, "ingest": 6000, "workspace": 3000, "auth_fail": 30}  # per minute
DEFAULT_QUOTAS = {"connections": 50, "regression_cases": 500, "harnesses": 200, "contracts": 500, "agent_versions": 2000,
                  "suites": 100, "action_policies": 100, "secrets": 50, "action_requests": 5000, "repro_cases": 1000,
                  "bundle_bytes": 2 * 1024 ** 3}
QUOTA_TABLES = {"connections": "connections", "regression_cases": "regression_cases", "harnesses": "harnesses",
                "contracts": "contracts", "agent_versions": "agent_versions", "suites": "suites",
                "action_policies": "action_policies", "secrets": "workspace_secrets", "action_requests": "action_requests", "repro_cases": "repro_cases"}


class RateLimited(Exception):
    def __init__(self, retry_after):
        self.retry_after = max(1, int(retry_after + 0.999))


class QuotaExceeded(Exception):
    def __init__(self, resource, limit):
        self.resource, self.limit = resource, limit


def parse_pairs(text, defaults, kind):
    """``"read=100,write=10"`` over ``defaults``; unknown names and non-positive values are configuration errors."""
    out = dict(defaults)
    for item in filter(None, (text or "").split(",")):
        name, _, value = item.partition("=")
        name = name.strip()
        if name not in defaults or not value.strip().isdigit() or int(value) < 1:
            raise ValueError(f"invalid {kind} setting: {name or item!r}")
        out[name] = int(value)
    return out


class SharedLimiter:
    """Token buckets in the database, judged by the DATABASE clock: one budget for the whole fleet of API processes.

    Costs one short serialised write per limited request, which is why it is opt-in (AGENTFABRIC_RATE_LIMIT_MODE=shared).
    Each bucket is locked on its own key (PostgreSQL advisory lock per bucket), so unrelated clients do not wait for each other."""

    def __init__(self, rates=None):
        self.rates = dict(DEFAULT_RATES, **(rates or {}))

    def _state(self, conn, bucket, per_minute):
        from .db import epoch_sql, for_update
        now = conn.execute(f"SELECT {epoch_sql(conn)}").fetchone()[0]
        row = conn.execute("SELECT tokens, updated_ts FROM rate_buckets WHERE bucket=?" + for_update(conn), (bucket,)).fetchone()
        tokens, updated = (float(per_minute), now) if row is None else (row["tokens"], row["updated_ts"])
        return min(float(per_minute), tokens + max(0.0, now - updated) * per_minute / 60.0), now

    def take(self, conn, key, cls, cost=1.0):
        from .db import tx
        bucket, per_minute = f"{cls}:{key}", self.rates[cls]
        with tx(conn, row=True, key="rl:" + bucket):
            tokens, now = self._state(conn, bucket, per_minute)
            if tokens < cost:
                raise RateLimited((cost - tokens) * 60.0 / per_minute)
            conn.execute("INSERT INTO rate_buckets(bucket,tokens,updated_ts) VALUES (?,?,?) ON CONFLICT(bucket) DO UPDATE SET "
                         "tokens=excluded.tokens, updated_ts=excluded.updated_ts", (bucket, tokens - cost, now))
        self._calls = getattr(self, "_calls", 0) + 1
        if self._calls % 5000 == 0:  # idle buckets are worthless; keep the table bounded
            self.prune(conn)

    def blocked(self, conn, key, cls):
        from .db import tx
        bucket = f"{cls}:{key}"
        with tx(conn, row=True, key="rl:" + bucket):
            tokens, _ = self._state(conn, bucket, self.rates[cls])
        return tokens < 1.0

    def prune(self, conn, older_than_s=3600):
        from .db import epoch_sql, tx
        with tx(conn):
            conn.execute(f"DELETE FROM rate_buckets WHERE updated_ts < {epoch_sql(conn)} - ?", (older_than_s,))


class Limiter:
    def __init__(self, rates=None, max_buckets=50_000, clock=time.monotonic):
        self.rates = dict(DEFAULT_RATES, **(rates or {}))
        self.max_buckets, self.clock = max_buckets, clock
        self._buckets, self._lock = {}, threading.Lock()

    def _bucket(self, key, cls, now):
        per_minute = self.rates[cls]
        tokens, last = self._buckets.get(key, (float(per_minute), now))
        tokens = min(float(per_minute), tokens + (now - last) * per_minute / 60.0)
        return tokens, per_minute

    def take(self, conn, key, cls, cost=1.0):  # ``conn`` is unused: the in-process limiter keeps its state in memory
        """Spend a token or raise RateLimited(retry_after_seconds)."""
        now = self.clock()
        with self._lock:
            tokens, per_minute = self._bucket((cls, key), cls, now)
            if tokens < cost:
                raise RateLimited((cost - tokens) * 60.0 / per_minute)
            self._store((cls, key), tokens - cost, now)

    def blocked(self, conn, key, cls):
        """True if ``key`` has no tokens left (checked without spending)."""
        now = self.clock()
        with self._lock:
            tokens, _ = self._bucket((cls, key), cls, now)
            return tokens < 1.0

    def _store(self, bucket, tokens, now):
        if len(self._buckets) >= self.max_buckets and bucket not in self._buckets:
            full = {k: v for k, v in self._buckets.items() if v[0] >= self.rates[k[0]] - 1e-9}  # idle = refilled
            for old in list(full)[: max(1, len(full) // 2)] or [next(iter(self._buckets))]:
                self._buckets.pop(old, None)
        self._buckets[bucket] = (tokens, now)


def enforce_quota(conn, workspace_id, resource, quotas):
    limit = quotas[resource]
    if resource == "bundle_bytes":
        used = conn.execute("SELECT COALESCE(SUM(bundle_size),0) FROM runs WHERE workspace_id=?", (workspace_id,)).fetchone()[0]
    else:
        used = conn.execute(f"SELECT COUNT(*) FROM {QUOTA_TABLES[resource]} WHERE workspace_id=?", (workspace_id,)).fetchone()[0]
    if used >= limit:
        raise QuotaExceeded(resource, limit)
