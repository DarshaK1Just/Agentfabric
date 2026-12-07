"""Runtime primitives shared by every connector: guarded egress, auth, rate limiting, retries, pagination, health.

Nothing here knows about a specific product. A connector is a manifest plus these primitives.
"""
import base64
import hmac
import http.client
import ipaddress
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from hashlib import sha256

READ_METHODS = frozenset({"GET", "HEAD"})
MAX_BODY = 4 * 1024 * 1024


class EgressDenied(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class EgressPolicy:
    """Where a tenant-supplied base URL may point. Default: public HTTPS hosts only (no loopback, private, link-local,
    metadata or reserved addresses, checked on every resolved address). ``allow_private`` is an explicit, deployment-level
    switch for local development and tests, never a per-tenant option."""

    def __init__(self, allow_private=False, allow_http=None, resolver=None):
        self.allow_private = allow_private
        self.allow_http = allow_private if allow_http is None else allow_http
        self.resolver = resolver or (lambda host: [i[4][0] for i in socket.getaddrinfo(host, None)])

    def resolve_checked(self, host):
        """Resolve ``host`` and return only addresses this policy allows; refuse if any resolved address is not allowed.
        Called again at connect time, so a name that changed between the preflight check and the connection (DNS rebinding)
        is judged on the address that is actually used."""
        try:
            addresses = self.resolver(host)
        except OSError:
            raise EgressDenied("unresolvable_host", "The host name did not resolve") from None
        if not addresses:
            raise EgressDenied("unresolvable_host", "The host name did not resolve")
        for raw in addresses:
            ip = ipaddress.ip_address(raw.split("%")[0])
            if not self.allow_private and (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                                           or ip.is_multicast or ip.is_unspecified):
                raise EgressDenied("private_address_refused", "That address is not reachable by connectors on this deployment")
        return addresses

    def check(self, url):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("https", "http") or not parts.hostname or parts.username or parts.password:
            raise EgressDenied("invalid_url", "Only http(s) URLs without embedded credentials are allowed")
        if parts.scheme == "http" and not self.allow_http:
            raise EgressDenied("https_required", "This deployment only allows HTTPS connector endpoints")
        self.resolve_checked(parts.hostname)
        return parts


def auth_headers(scheme, secret):
    """Headers for a stored credential. The secret is used for the request and never logged or returned."""
    if scheme in ("none", None) or not secret:
        return {}
    if scheme == "bearer":
        return {"Authorization": f"Bearer {secret}"}
    if scheme == "api_key":
        return {"X-API-Key": secret}
    if scheme == "basic":
        return {"Authorization": "Basic " + base64.b64encode(secret.encode()).decode()}
    return {}


def redact(text, *secrets):
    text = str(text)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


class RateLimiter:
    """Token bucket. ``acquire`` blocks (bounded by ``max_wait_s``) rather than dropping work."""

    def __init__(self, rate_per_s, burst=1, clock=time.monotonic, sleep=time.sleep):
        self.rate, self.burst, self.clock, self.sleep = float(rate_per_s), float(burst), clock, sleep
        self.tokens, self.stamp, self.lock = float(burst), clock(), threading.Lock()

    def acquire(self, max_wait_s=30.0):
        deadline = self.clock() + max_wait_s
        while True:
            with self.lock:
                now = self.clock()
                self.tokens = min(self.burst, self.tokens + (now - self.stamp) * self.rate)
                self.stamp = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return True
                wait = (1 - self.tokens) / self.rate
            if self.clock() + wait > deadline:
                return False
            self.sleep(wait)


class RetryPolicy:
    def __init__(self, max_attempts=3, backoff_s=0.2, retry_on=(429, 502, 503, 504), sleep=time.sleep):
        self.max_attempts, self.backoff_s, self.retry_on, self.sleep = max_attempts, backoff_s, tuple(retry_on), sleep

    @classmethod
    def from_manifest(cls, manifest, **kw):
        spec = manifest.get("retry") or {}
        return cls(spec.get("max_attempts", 3), spec.get("backoff_s", 0.2), spec.get("retry_on", (429, 502, 503, 504)), **kw)

    def delay(self, attempt, retry_after=None):
        if retry_after is not None:
            return min(float(retry_after), 30.0)
        return min(self.backoff_s * (2 ** attempt), 30.0)


class Response:
    def __init__(self, status, headers, body, attempts):
        self.status, self.headers, self.body, self.attempts = status, headers, body, attempts

    def json(self):
        return json.loads(self.body.decode("utf-8"))


class HttpClient:
    """Guarded, rate-limited, retrying HTTP client. Only methods in ``allowed_methods`` are ever sent; a verifier is built
    with GET/HEAD only, so a read-only contract cannot write even by mistake or by a hostile manifest."""

    def __init__(self, base_url, *, policy=None, headers=None, rate=None, retry=None, timeout_s=8.0, allowed_methods=READ_METHODS):
        self.base_url = base_url.rstrip("/")
        self.policy, self.headers = policy or EgressPolicy(), dict(headers or {})
        self.rate, self.retry, self.timeout_s = rate, retry or RetryPolicy(), timeout_s
        self.allowed_methods = frozenset(allowed_methods)
        self.requests = 0
        self.opener = _pinned(self.policy)

    def request(self, method, path, query=None):
        if method not in self.allowed_methods:
            raise EgressDenied("method_not_allowed", f"{method} is not permitted for this connector")
        if not path.startswith("/") or "://" in path:
            raise EgressDenied("invalid_path", "Connector paths are relative to the configured base URL")
        url = self.base_url + path + ("?" + urllib.parse.urlencode(query) if query else "")
        self.policy.check(url)
        last = None
        for attempt in range(self.retry.max_attempts):
            if self.rate is not None and not self.rate.acquire():
                raise EgressDenied("rate_limited_locally", "The connector's own rate limit was exceeded")
            self.requests += 1
            request = urllib.request.Request(url, method=method, headers={"Accept": "application/json", **self.headers})
            try:
                with self.opener.open(request, timeout=self.timeout_s) as response:
                    body = response.read(MAX_BODY + 1)
                    if len(body) > MAX_BODY:
                        raise EgressDenied("response_too_large", f"The response exceeded {MAX_BODY} bytes")
                    return Response(response.status, dict(response.headers), body, attempt + 1)
            except urllib.error.HTTPError as exc:
                last = Response(exc.code, dict(exc.headers or {}), exc.read(MAX_BODY) if exc.fp else b"", attempt + 1)
                if exc.code not in self.retry.retry_on or attempt + 1 >= self.retry.max_attempts:
                    return last
                self.retry.sleep(self.retry.delay(attempt, (exc.headers or {}).get("Retry-After")))
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = exc
                if attempt + 1 >= self.retry.max_attempts:
                    raise ConnectionFailure(type(exc).__name__) from None
                self.retry.sleep(self.retry.delay(attempt))
        if isinstance(last, Response):
            return last
        raise ConnectionFailure("unreachable")


def _connect_checked(policy, host, port, timeout):
    """Open a socket to an address that passed the egress policy *at this moment*; never to a name."""
    last = None
    for address in policy.resolve_checked(host):
        try:
            return socket.create_connection((address.split("%")[0], port), timeout)
        except OSError as exc:
            last = exc
    raise last or OSError("no address")


def _pinned(policy):
    class Http(http.client.HTTPConnection):
        def connect(self):
            self.sock = _connect_checked(policy, self.host, self.port, self.timeout)

    class Https(http.client.HTTPSConnection):
        def connect(self):
            sock = _connect_checked(policy, self.host, self.port, self.timeout)
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)

    class HttpHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(Http, req)

    class HttpsHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(Https, req, context=self._context)

    return urllib.request.build_opener(_NoRedirect, HttpHandler, HttpsHandler)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect could move a checked URL to an unchecked one; refuse them."""

    def redirect_request(self, *args, **kwargs):
        return None


class ConnectionFailure(Exception):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


def paginate_pages(fetch, style="none", *, start=None, cursor_param="cursor", cursor_field="next_cursor", items_field="items",
                   offset_param="offset", limit_param="limit", page_size=100, page_param="page", max_pages=1000):
    """Yield ``(items, next_query)`` per page; ``next_query`` is None after the last page. ``start`` resumes from a saved query,
    so a pull that stopped midway continues where it stopped instead of starting over."""
    query = dict(start) if start else {}
    if style != "none" and limit_param not in query:
        query[limit_param] = page_size
    for _ in range(max_pages):
        body = fetch(dict(query))
        items = body.get(items_field, []) if isinstance(body, dict) else body
        nxt = None
        if style != "none" and items:
            if style == "cursor":
                token = body.get(cursor_field) if isinstance(body, dict) else None
                nxt = {**query, cursor_param: token} if token else None
            elif style == "offset":
                nxt = {**query, offset_param: query.get(offset_param, 0) + len(items)}
            elif style == "page":
                nxt = {**query, page_param: query.get(page_param, 1) + 1}
        yield items, nxt
        if nxt is None:
            return
        query = nxt


def paginate(fetch, style="none", *, cursor_param="cursor", cursor_field="next_cursor", items_field="items",
             offset_param="offset", limit_param="limit", page_size=100, page_param="page", max_pages=1000, max_items=100_000):
    """Yield items across pages. ``fetch(query) -> parsed JSON``. Stops at the declared bounds, never loops forever."""
    query, pages, seen = {}, 0, 0
    if style != "none":
        query[limit_param] = page_size
    while pages < max_pages and seen < max_items:
        body = fetch(dict(query))
        items = body.get(items_field, []) if isinstance(body, dict) else body
        for item in items:
            yield item
            seen += 1
            if seen >= max_items:
                return
        pages += 1
        if style == "none" or not items:
            return
        if style == "cursor":
            token = body.get(cursor_field) if isinstance(body, dict) else None
            if not token:
                return
            query[cursor_param] = token
        elif style == "offset":
            query[offset_param] = query.get(offset_param, 0) + len(items)
        elif style == "page":
            query[page_param] = query.get(page_param, 1) + 1
        else:
            return


def health_check(client, spec):
    """Run a manifest health spec. Returns a diagnosis, not just a boolean, so a failed connection can be fixed."""
    spec = spec or {"path": "/", "method": "GET", "expect_status": [200]}
    started = time.monotonic()
    try:
        response = client.request(spec.get("method", "GET"), spec["path"])
    except EgressDenied as exc:
        return {"ok": False, "stage": "policy", "code": exc.code, "message": str(exc), "elapsed_ms": 0}
    except ConnectionFailure as exc:
        return {"ok": False, "stage": "network", "code": "unreachable", "message": f"Could not connect ({exc.kind})",
                "elapsed_ms": round((time.monotonic() - started) * 1000)}
    elapsed = round((time.monotonic() - started) * 1000)
    if response.status in (401, 403):
        return {"ok": False, "stage": "auth", "code": "credential_rejected", "http_status": response.status,
                "message": "The endpoint rejected the credential or its scope", "elapsed_ms": elapsed}
    if response.status not in spec.get("expect_status", [200]):
        return {"ok": False, "stage": "protocol", "code": "unexpected_status", "http_status": response.status,
                "message": f"Expected {spec.get('expect_status', [200])}, got {response.status}", "elapsed_ms": elapsed}
    return {"ok": True, "stage": "ok", "code": "healthy", "http_status": response.status, "elapsed_ms": elapsed,
            "attempts": response.attempts}


def hmac_signature(secret, body):
    return "sha256=" + hmac.new(secret.encode(), body, sha256).hexdigest()


def hmac_valid(secret, body, header):
    return bool(header) and hmac.compare_digest(hmac_signature(secret, body), header)


def credential_state(rotation_days, set_at_epoch, now=None):
    """Lifecycle: ok / rotate_soon (last 20% of the window) / expired. Without a rotation policy it never expires."""
    if not rotation_days:
        return "ok"
    age = ((now or time.time()) - set_at_epoch) / 86400
    return "expired" if age >= rotation_days else "rotate_soon" if age >= rotation_days * 0.8 else "ok"
