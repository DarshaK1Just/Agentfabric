"""Registered agent revisions. A run is only ever bound to a registered revision.

``policy`` selects the executor. ``unprotected`` is a reference blind-retry
executor (a controlled fixture, not the user's own agent). ``governed`` is the
AgentFabric runtime. ``config`` is part of the hashed identity, so changing it
changes ``policy_hash`` and invalidates earlier evidence.
"""

from .util import sha256_json

REVISIONS = {
    "baseline/unprotected-v1.0": {
        "policy": "unprotected",
        "description": "Reference blind-retry executor: no journal, no effect identity, no capability checks.",
        "config": {"retries": 2},
    },
    "candidate/governed-v1.2": {
        "policy": "governed",
        "description": "AgentFabric runtime with journaled effect intent and a read-only CRM capability.",
        "config": {"crm_write": "deny"},
    },
    "candidate/governed-v1.1": {
        "policy": "governed",
        "description": "Governed runtime with a mis-scoped capability grant that permits CRM writes.",
        "config": {"crm_write": "allow"},
    },
}


class UnknownRevision(KeyError):
    pass


def get_revision(name):
    try:
        entry = REVISIONS[name]
    except KeyError:
        raise UnknownRevision(name) from None
    return {"id": name, **entry, "policy_hash": policy_hash(name)}


def policy_hash(name):
    entry = REVISIONS[name]
    return sha256_json({"revision": name, "policy": entry["policy"], "config": entry["config"]})


def list_revisions():
    return [get_revision(name) for name in REVISIONS]
