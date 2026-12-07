"""Pluggable read-only outcome verification.

``ReadOnlyHttpProvider`` is built from a manifest's ``verification`` block and exposes the same read-only provider
contract the contract engine already uses (``identity``/``status``/``get``/``list``). It can only issue GET/HEAD.
Authority is bound the same way as the Stripe adapter: the provider itself says which account and environment the
credential belongs to, and an expected account/environment declared by the operator is only a claim compared against it.
"""
import re

from .kit import ConnectionFailure, EgressDenied, HttpClient

ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def _ok(data):
    return {"status": "ok", "reason": None, "data": data}


def _unavailable(reason):
    return {"status": "unavailable", "reason": reason, "data": None}


def _dig(document, dotted):
    for part in dotted.split("."):
        if not isinstance(document, dict) or part not in document:
            return None
        document = document[part]
    return document


class ReadOnlyHttpProvider:
    kind = "readonly_http"

    def __init__(self, name, verification, client, *, expected_account=None, expected_environment=None, workspace_credential=True):
        self.name, self.spec, self.client = name, verification, client
        self.expected_account, self.expected_environment = expected_account, expected_environment
        self.workspace_credential = workspace_credential
        self._authority = None

    def authority(self):
        """Ask the provider whose credential this is. Cached for the lifetime of the object (one request)."""
        if self._authority is not None:
            return self._authority
        spec = self.spec["authority"]
        try:
            response = self.client.request("GET", spec["account_path"])
        except (EgressDenied, ConnectionFailure) as exc:
            self._authority = {"state": "unavailable", "reason": getattr(exc, "code", None) or getattr(exc, "kind", "unreachable")}
            return self._authority
        if response.status in (401, 403):
            self._authority = {"state": "rejected", "reason": "provider_auth_rejected"}
            return self._authority
        if response.status != 200:
            self._authority = {"state": "unavailable", "reason": f"http_{response.status}"}
            return self._authority
        try:
            document = response.json()
        except ValueError:
            self._authority = {"state": "unavailable", "reason": "unreadable_account_response"}
            return self._authority
        account = _dig(document, spec["account_field"])
        environment = _dig(document, spec["environment_field"]) if spec.get("environment_field") else None
        state = "verified" if isinstance(account, (str, int)) and account != "" else "unavailable"
        reason = None if state == "verified" else "account_not_reported"
        if state == "verified" and self.expected_account is not None and str(account) != str(self.expected_account):
            state, reason = "mismatch", "account_differs_from_expectation"
        if state == "verified" and self.expected_environment is not None and str(environment) != str(self.expected_environment):
            state, reason = "mismatch", "environment_differs_from_expectation"
        self._authority = {"state": state, "reason": reason, "account": str(account) if account is not None else None,
                           "environment": str(environment) if environment is not None else None}
        return self._authority

    def identity(self):
        authority = self.authority()
        return {"kind": self.kind, "name": self.name, "access": "workspace_credential" if self.workspace_credential else "deployment",
                "provider_account": authority.get("account") if authority["state"] == "verified" else None,
                "environment": authority.get("environment") if authority["state"] == "verified" else None,
                "account_verified": authority["state"] == "verified"}

    def status(self):
        authority = self.authority()
        return {"kind": self.kind, "state": "ready" if authority["state"] == "verified" else "blocked", "mode": "read_only",
                "reason": authority.get("reason")}

    def get(self, obj, ident):
        spec = (self.spec.get("objects") or {}).get(obj)
        if spec is None:
            return _unavailable("unsupported_object")
        if not isinstance(ident, str) or not ID.match(ident):
            return _unavailable("invalid_identifier")
        if self.authority()["state"] != "verified":
            return _unavailable("provider_authority_unverified")
        try:
            response = self.client.request(spec.get("method", "GET"), spec["path"].replace("{id}", ident))
        except (EgressDenied, ConnectionFailure) as exc:
            return _unavailable(getattr(exc, "code", None) or getattr(exc, "kind", "unreachable"))
        if response.status == 404:
            return {"status": "not_found", "reason": "not_found", "data": None}
        if response.status != 200:
            return _unavailable(f"http_{response.status}")
        try:
            return _ok(response.json())
        except ValueError:
            return _unavailable("unreadable_response")

    def list(self, obj, flt):
        return _unavailable("list_unsupported")
