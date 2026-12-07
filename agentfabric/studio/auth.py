"""Workspace-scoped API keys and an audit trail for privileged actions.

Tokens look like ``afk_<key_id_hex>.<secret>``. Only a SHA-256 of the secret is
stored. Roles: ``viewer`` (read), ``operator`` (read + start jobs + manage cases
and connections), ``ingest`` (event ingestion only, cannot read anything).
"""

import hmac
import json
import secrets
from dataclasses import dataclass

from .db import tx
from .util import new_id, now_iso, sha256_text

READ_ROLES = frozenset({"viewer", "operator"})
WRITE_ROLES = frozenset({"operator"})
INGEST_ROLES = frozenset({"ingest"})


class AuthError(Exception):
    def __init__(self, code, status):
        super().__init__(code)
        self.code = code
        self.status = status


PERMISSIONS = frozenset({"reconcile", "approve", "secrets", "accept_risk"})


@dataclass(frozen=True)
class Principal:
    workspace_id: str
    key_id: str
    role: str
    permissions: frozenset = frozenset()


def create_workspace(conn, name):
    ws_id = new_id("ws")
    with tx(conn):
        conn.execute("INSERT INTO workspaces(id,name,created_at) VALUES (?,?,?)", (ws_id, name, now_iso()))
    return ws_id


def create_key(conn, workspace_id, role, label, connection_id=None, permissions=()):
    """Return the token exactly once; it cannot be recovered later."""
    if role not in ("viewer", "operator", "ingest"):
        raise ValueError("invalid role")
    permissions = sorted(set(permissions))
    if set(permissions) - PERMISSIONS or (permissions and role != "operator"):
        raise ValueError("permissions are only for operator keys and must be known")
    key_id = new_id("key")
    secret = secrets.token_urlsafe(32)
    with tx(conn):
        conn.execute(
            "INSERT INTO api_keys(id,workspace_id,role,secret_hash,label,created_at,connection_id,permissions) VALUES (?,?,?,?,?,?,?,?)",
            (key_id, workspace_id, role, sha256_text(secret), label, now_iso(), connection_id, ",".join(permissions)),
        )
    return key_id, f"afk_{key_id[4:]}.{secret}"


def revoke_key(conn, key_id):
    with tx(conn):
        conn.execute("UPDATE api_keys SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (now_iso(), key_id))


def authenticate(conn, header):
    if not header or not header.startswith("Bearer "):
        raise AuthError("unauthorized", 401)
    token = header[7:].strip()
    if not token.startswith("afk_") or len(token) > 256:
        raise AuthError("unauthorized", 401)
    try:
        key_id_tail, secret = token[4:].split(".", 1)
    except ValueError:
        raise AuthError("unauthorized", 401) from None
    key_id = f"key_{key_id_tail}"
    row = conn.execute("SELECT * FROM api_keys WHERE id=?", (key_id,)).fetchone()
    # Always hash so unknown ids and bad secrets take comparable time.
    candidate = sha256_text(secret)
    stored = row["secret_hash"] if row else "0" * 64
    if not hmac.compare_digest(candidate, stored) or row is None or row["revoked_at"] is not None:
        raise AuthError("unauthorized", 401)
    if row["expires_at"] is not None and row["expires_at"] <= now_iso():
        raise AuthError("unauthorized", 401)  # a rotated-out key whose grace window has ended
    return Principal(workspace_id=row["workspace_id"], key_id=row["id"], role=row["role"],
                     permissions=frozenset(p for p in (row["permissions"] or "").split(",") if p))


def authorize(principal, allowed_roles):
    if principal.role not in allowed_roles:
        raise AuthError("forbidden", 403)


def audit(conn, principal, action, subject=None, outcome="ok", detail=None):
    """Append-only; callers must not pass secrets or payload bodies."""
    conn.execute(
        "INSERT INTO audit_log(ts,workspace_id,key_id,action,subject,outcome,detail_json) VALUES (?,?,?,?,?,?,?)",
        (now_iso(), principal.workspace_id if principal else None, principal.key_id if principal else None,
         action, subject, outcome, json.dumps(detail or {}, sort_keys=True)),
    )
