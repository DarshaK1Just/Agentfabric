"""Encrypted per-workspace secrets (provider credentials) with master-key rotation.

* AES-256-GCM (``cryptography``, optional dependency: requirements-secrets.lock). The associated data binds a ciphertext to
  ``workspace | name | key id``, so a row copied to another workspace, another name, or re-labelled with another key id
  fails authentication instead of decrypting.
* Master keys come ONLY from the environment (``AGENTFABRIC_SECRET_KEYS="id1:<base64 32 bytes>,id2:<...>"``). The first is
  active (used to encrypt); all listed keys can decrypt. They are never stored in the database, logged or returned.
  Rotation = add the new key FIRST, run ``rotate-secret-keys`` (re-encrypts every row), then remove the old key.
* Plaintext exists only in memory, only while a provider call is being prepared. No API returns it.
* Not a KMS/HSM: whoever can read the process environment holds the master keys. Use a managed secret store to inject them.
"""
import base64
import binascii
import os
import re

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:  # pragma: no cover - exercised when the optional dependency is absent
    AESGCM = None
    InvalidTag = Exception

KEY_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
NAME = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")
VERSION = b"agentfabric.secret/1"


class VaultError(Exception):
    pass


class SecretUnreadable(VaultError):
    """The ciphertext failed authentication or its key is not configured."""


def parse_keys(spec):
    """``"id:base64,id2:base64"`` -> ordered ``[(id, key_bytes)]``. Raises VaultError on any malformed entry."""
    keys = []
    for item in filter(None, (spec or "").split(",")):
        key_id, _, material = item.strip().partition(":")
        try:
            raw = base64.urlsafe_b64decode(material + "=" * (-len(material) % 4))
        except (binascii.Error, ValueError):
            raw = b""
        if not KEY_ID.match(key_id) or len(raw) != 32 or any(key_id == k for k, _ in keys):
            raise VaultError("AGENTFABRIC_SECRET_KEYS entries must be unique '<id>:<base64 of 32 bytes>'")
        keys.append((key_id, raw))
    return keys


def generate_key():
    return base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")


class Vault:
    def __init__(self, keys):
        if AESGCM is None:
            raise VaultError("secret storage needs the cryptography package (pip install -r requirements-secrets.lock)")
        if not keys:
            raise VaultError("no secret keys configured")
        self._keys = dict(keys)
        self.active = keys[0][0]

    @property
    def key_ids(self):
        return list(self._keys)

    @staticmethod
    def _aad(workspace, name, key_id):
        return b"|".join((VERSION, workspace.encode(), name.encode(), key_id.encode()))

    def encrypt(self, workspace, name, plaintext, key_id=None):
        key_id = key_id or self.active
        nonce = os.urandom(12)
        blob = AESGCM(self._keys[key_id]).encrypt(nonce, plaintext.encode(), self._aad(workspace, name, key_id))
        return key_id, base64.b64encode(nonce + blob).decode()

    def decrypt(self, workspace, name, key_id, ciphertext):
        key = self._keys.get(key_id)
        if key is None:
            raise SecretUnreadable("the key that encrypted this secret is not configured")
        try:
            raw = base64.b64decode(ciphertext)
            return AESGCM(key).decrypt(raw[:12], raw[12:], self._aad(workspace, name, key_id)).decode()
        except (InvalidTag, ValueError, binascii.Error):
            raise SecretUnreadable("the secret failed authentication") from None


def open_vault(settings):
    """The configured Vault, or None when no keys are set (secret endpoints then answer 503)."""
    keys = parse_keys(settings.secret_keys)
    return Vault(keys) if keys else None


def rotate_all(conn, vault):
    """Re-encrypt every stored secret with the active key. Returns ``{"rotated": n, "unreadable": [names]}``."""
    from .db import tx
    rotated, unreadable = 0, []
    rows = conn.execute("SELECT id,workspace_id,name,key_id,ciphertext FROM workspace_secrets").fetchall()
    for row in rows:
        if row["key_id"] == vault.active:
            continue
        try:
            plain = vault.decrypt(row["workspace_id"], row["name"], row["key_id"], row["ciphertext"])
        except SecretUnreadable:
            unreadable.append(f"{row['workspace_id']}/{row['name']}")
            continue
        key_id, blob = vault.encrypt(row["workspace_id"], row["name"], plain)
        with tx(conn):
            conn.execute("UPDATE workspace_secrets SET key_id=?, ciphertext=? WHERE id=? AND key_id=?",
                         (key_id, blob, row["id"], row["key_id"]))
        rotated += 1
    return {"rotated": rotated, "unreadable": unreadable}
