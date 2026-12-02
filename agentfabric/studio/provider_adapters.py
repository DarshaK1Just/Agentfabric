"""Read-only adapters that let a contract ask a provider what really happened.

Every adapter exposes ``get(object, id)`` and ``list(object, filter)`` and returns
``{"status": "ok" | "not_found" | "unavailable", "reason": ..., "data": ...}``. There is no write path: this
module cannot create, refund, cancel or modify anything at a provider.

Adapters:
  LedgerProvider  reads an effect ledger (the independent SQLite ledgers used by the native scenarios).
  StripeTestProvider  reads Stripe in TEST MODE only. It refuses any key that is not a test key, so a live
                      credential cannot be used even by mistake. Without a configured test key it reports itself
                      as ``blocked``; it never fabricates a result.
"""
import hashlib
import json
import os
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing

STRIPE_BASE = "https://api.stripe.com"
TEST_KEY = re.compile(r"^(sk|rk)_test_[A-Za-z0-9]{8,}$")
STRIPE_OBJECTS = {"refund": "refunds", "payment_intent": "payment_intents", "charge": "charges"}
STRIPE_ID = re.compile(r"^[a-z]{1,4}_[A-Za-z0-9]{6,60}$")
FILTERS = {"refund": {"payment_intent", "charge"}, "charge": {"payment_intent"}, "payment_intent": {"customer"}}


def ok(data):
    return {"status": "ok", "reason": None, "data": data}


def missing():
    return {"status": "not_found", "reason": "not_found", "data": None}


def unavailable(reason):
    return {"status": "unavailable", "reason": reason, "data": None}


class LedgerProvider:
    """An effect ledger opened read-only. ``object`` is always ``effect``."""

    kind = "ledger"

    def __init__(self, path, grants=None):
        self.path = str(path)
        self.grants = frozenset(grants or ())  # workspace NAMES allowed to read this ledger; empty = no workspace

    def identity(self):
        return {"kind": self.kind, "access": "workspace_grant", "grants": sorted(self.grants)}

    def status(self):
        return {"kind": self.kind, "state": "ready" if os.path.exists(self.path) else "blocked",
                "mode": "local", "reason": None if os.path.exists(self.path) else "ledger file not found"}

    def _rows(self, where="", args=()):
        uri = "file:" + urllib.parse.quote(self.path) + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute(
                "SELECT ordinal,operation,subject,amount,effect_key,receipt_json FROM effects " + where, args)]

    def get(self, obj, ident):
        if obj != "effect":
            return unavailable("unsupported_object")
        try:
            rows = self._rows("WHERE effect_key=? OR CAST(ordinal AS TEXT)=? LIMIT 1", (ident, ident))
        except sqlite3.Error:
            return unavailable("provider_unreachable")
        return ok(self._shape(rows[0])) if rows else missing()

    def list(self, obj, flt):
        if obj != "effect":
            return unavailable("unsupported_object")
        allowed = {"subject", "operation", "effect_key"}
        if set(flt) - allowed:
            return unavailable("unsupported_filter")
        clause = " AND ".join(f"{k}=?" for k in flt)
        try:
            rows = self._rows("WHERE " + clause if clause else "", tuple(flt.values()))
        except sqlite3.Error:
            return unavailable("provider_unreachable")
        return ok([self._shape(r) for r in rows])

    @staticmethod
    def _shape(row):
        row["receipt"] = json.loads(row.pop("receipt_json") or "null")
        return row


class StripeTestProvider:
    """Stripe test mode, GET only."""

    kind = "stripe_test"

    def __init__(self, api_key=None, base_url=STRIPE_BASE, timeout=8.0, no_key_reason=None, account_id=None,
                 account_verified=False, workspace_credential=False):
        self.api_key, self.base_url, self.timeout = api_key, base_url.rstrip("/"), timeout
        self.no_key_reason = no_key_reason
        self.account_id = account_id  # the provider account this credential belongs to
        self.account_verified = bool(account_verified)  # True only if the PROVIDER confirmed it when the credential was stored
        self.workspace_credential = bool(workspace_credential)  # a credential the workspace stored itself (high-assurance mode)

    def identity(self):
        """Which credential and environment produced a read. Recorded in the evidence, so a verdict says whose key saw what."""
        key = self.api_key or ""
        return {"kind": self.kind, "mode": "test", "account": self.account_id, "account_verified": self.account_verified,
                "credential": hashlib.sha256(("agentfabric.cred|" + key).encode()).hexdigest()[:16] if key else None}

    def status(self):
        if not self.api_key:
            return {"kind": self.kind, "state": "blocked", "mode": "test",
                    "reason": self.no_key_reason or "no Stripe test key configured (set AGENTFABRIC_STRIPE_TEST_KEY to an sk_test_ or rk_test_ key)"}
        host = urllib.parse.urlparse(self.base_url).hostname
        if host not in ("api.stripe.com", "127.0.0.1", "localhost"):
            return {"kind": self.kind, "state": "blocked", "mode": "test",
                    "reason": "the Stripe base URL must be api.stripe.com or a loopback test double"}
        if not TEST_KEY.match(self.api_key):
            return {"kind": self.kind, "state": "blocked", "mode": "test",
                    "reason": "the configured key is not a Stripe test-mode key; live keys are refused"}
        return {"kind": self.kind, "state": "ready", "mode": "test", "reason": None}

    def _request(self, path, query=None):
        if self.status()["state"] != "ready":
            return unavailable("provider_blocked")
        url = self.base_url + path + ("?" + urllib.parse.urlencode(query) if query else "")
        req = urllib.request.Request(url, method="GET", headers={
            "Authorization": "Bearer " + self.api_key, "Stripe-Version": "2024-06-20", "User-Agent": "agentfabric-verifier"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                data = json.loads(response.read(2_000_000))
            objects = data.get("data", []) if isinstance(data, dict) and isinstance(data.get("data"), list) else [data]
            if any(isinstance(o, dict) and o.get("livemode") is True for o in objects):
                # A test-mode credential must never be used to vouch for a live-mode object (environment confusion).
                return unavailable("provider_object_environment_mismatch")
            return ok(data)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return missing()
            return unavailable("provider_auth_rejected" if exc.code in (401, 403) else f"provider_http_{exc.code}")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return unavailable("provider_unreachable")

    def verify_account(self):
        """Ask the provider which account this credential belongs to (GET /v1/account, a supported interface). Never trusts
        configuration: returns ``{"status": "ok", "account": "acct_..."}`` or the provider's refusal/unavailability."""
        got = self._request("/v1/account")
        if got["status"] != "ok":
            return got
        ident = got["data"].get("id") if isinstance(got["data"], dict) else None
        if not isinstance(ident, str) or not re.fullmatch(r"acct_[A-Za-z0-9]{6,40}", ident):
            return unavailable("provider_returned_no_account_identity")
        return {"status": "ok", "reason": None, "account": ident, "data": None}

    def get(self, obj, ident):
        if obj not in STRIPE_OBJECTS or not STRIPE_ID.match(ident):
            return unavailable("unsupported_object_or_id")
        return self._request(f"/v1/{STRIPE_OBJECTS[obj]}/{ident}")

    def list(self, obj, flt):
        if obj not in STRIPE_OBJECTS or set(flt) - FILTERS.get(obj, set()):
            return unavailable("unsupported_filter")
        if any(not isinstance(v, str) or not STRIPE_ID.match(v) for v in flt.values()):
            return unavailable("unsupported_filter")
        got = self._request(f"/v1/{STRIPE_OBJECTS[obj]}", {**flt, "limit": 100})
        if got["status"] != "ok":
            return got
        if got["data"].get("has_more"):
            return unavailable("too_many_results_to_verify")
        return ok(got["data"].get("data", []))


def load_providers(env=None, ledgers=None):
    """Providers available to this deployment. Ledgers come from code (tests, native scenarios); Stripe from env."""
    env = os.environ if env is None else env
    configured = {}
    grants = {}
    for item in filter(None, (env.get("AGENTFABRIC_LEDGERS") or "").split(",")):
        # name=path@workspace[+workspace...]: a ledger is readable ONLY by the workspaces named after '@'
        name, _, rest = item.partition("=")
        path, _, who = rest.partition("@")
        if re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", name) and path:
            configured[name] = path
            grants[name] = [w for w in who.split("+") if w]
    found = {name: LedgerProvider(path, grants.get(name)) for name, path in {**configured, **(ledgers or {})}.items()}
    found["stripe"] = StripeTestProvider(env.get("AGENTFABRIC_STRIPE_TEST_KEY") or None,
                                         env.get("AGENTFABRIC_STRIPE_BASE_URL") or STRIPE_BASE)
    return found
