"""Verification bindings and verification evidence.

A **binding** is an explicit, operator-created statement: "for traces carrying attribute A, object O of connector C describes the
outcome; state field F equal to E means success". It is the only way an independent outcome can enter an assurance answer. It is
bound to the connector's *current* authority (the fingerprint of manifest, endpoint, credential revision and expectations), so a
connector that is later changed, expires or reports another account stops supporting it until it is verified again.

**Verification evidence** is the immutable record of one authorized read-only read (provider, account and environment the provider
reported, object, identifier, observed state, the trace snapshot it was taken for, and the plan step that authorized it). It is
appended, never updated; a later read is a new row. It never rewrites a telemetry verdict.

A state on its own does not show that the object is the one the trace acted on: the identifier comes from the agent's own telemetry.
A binding can therefore name provider fields that must agree with trace attributes (``match_fields``) and the object's creation time
(``created_field``). Evidence without either is reported as compared by state only.

Each row has a checksum, which detects corruption. Anyone who can write to the database can recompute a checksum, so with
``AGENTFABRIC_EVIDENCE_KEY`` set rows also carry an HMAC seal, and rows with no valid seal are not trusted. A seal cannot show that a
row was deleted, and does not protect against someone who holds the key.
"""
import hashlib
import hmac
import json
import os
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from . import connectors as cx
from .db import tx
from .util import new_id, now_iso, sha256_json

DEFAULT_FAILURE = ("failed", "error", "rejected")
DEFAULT_UNKNOWN = ("unknown", "pending", "unconfirmed")
CREATED_TOLERANCE_S = 300  # clock difference allowed between the provider and the trace
MIN_KEY_LENGTH = 32


class VerificationError(Exception):
    def __init__(self, code, message, status=422):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def classify(value, expected, failure_values, unknown_values):
    """success / failure / unknown / other. A state that is none of the three declared kinds is its own class, never rounded."""
    text = str(value)
    return ("success" if text == str(expected) else "failure" if text in failure_values else "unknown" if text in unknown_values else "other")


def _key():
    key = os.environ.get("AGENTFABRIC_EVIDENCE_KEY", "")
    if key and len(key) < MIN_KEY_LENGTH:
        raise VerificationError("evidence_key_too_short", f"AGENTFABRIC_EVIDENCE_KEY needs at least {MIN_KEY_LENGTH} characters", 500)
    return key.encode()


def _body(row):
    body = {"workspace": row["workspace_id"], "trace": row["trace_id"], "watermark": row["trace_watermark"], "binding": row["binding_id"],
            "connector": row["connector_id"], "fingerprint": row["connector_fingerprint"], "account": row["provider_account"],
            "environment": row["provider_environment"], "object": row["object"], "identifier": row["identifier"], "status": row["status"],
            "state": row["state_value"], "class": row["classification"], "reason": row["reason"], "at": row["observed_at"]}
    if row["match_result"] is not None:  # absent from rows written before migration 24, whose checksums must stay valid
        body["match"] = row["match_result"]
    return body


def _seal(row, key):
    """Covers every stored column, including the ones the checksum leaves out."""
    content = {**_body(row), "id": row["id"], "revision": row["connector_config_revision"], "plan": row["plan_id"], "step": row["step_id"]}
    return hmac.new(key, sha256_json(content).encode(), hashlib.sha256).hexdigest()


def _integrity(row):
    """(trusted, kind). With a key configured only a valid seal counts, so stripping the seal is not a way around it."""
    if sha256_json(_body(row)) != row["evidence_hash"]:
        return False, "checksum_mismatch"
    key = _key()
    if key:
        if not row["seal"]:
            return False, "unsealed"
        valid = hmac.compare_digest(row["seal"], _seal(row, key))
        return valid, "sealed" if valid else "seal_mismatch"
    return (False, "seal_unverifiable_without_key") if row["seal"] else (True, "checksum_only")


def _field(data, path):
    for part in path.split("."):
        data = data.get(part) if isinstance(data, dict) else None
    return data


def _same(a, b):
    if str(a) == str(b):
        return True
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except InvalidOperation:
        return False


def _epoch(value):
    """Seconds since 1970 from a Unix time or an ISO 8601 text; None when it is neither."""
    try:
        if isinstance(value, (int, float)) or str(value).replace(".", "", 1).isdigit():
            return float(value)
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return None


def _match(conn, ws, trace_id, binding_row, data):
    """Is this object the one the trace acted on? Returns {"checked": [...], "different": [...], "missing": [...]}."""
    fields, created = json.loads(binding_row["match_fields"]), binding_row["created_field"]
    out = {"checked": sorted(fields) + ([created] if created else []), "different": [], "missing": []}
    if not out["checked"]:
        return out
    from . import intelligence
    comp = intelligence.trace_completeness(conn, ws, trace_id)
    spans = comp["roots"] + comp["spans"]
    for field, attribute in sorted(fields.items()):
        theirs = _field(data, field)
        # Every value the trace gives for the attribute must agree: a trace that names two amounts does not match either.
        ours = {str(v) for v in ((s.get("attributes") or {}).get(attribute) for s in spans) if v not in (None, "")}
        if theirs in (None, "") or not ours:
            out["missing"].append(field)
        elif not all(_same(theirs, v) for v in ours):
            out["different"].append(field)
    if created:
        at = _epoch(_field(data, created))
        if at is None or not spans:
            out["missing"].append(created)
        elif at < min(int(s["start_ns"]) for s in spans) / 1e9 - CREATED_TOLERANCE_S:
            out["different"].append(created)
    return out


def _connector(conn, ws, connector_id):
    row = conn.execute("SELECT * FROM connector_instances WHERE id=? AND workspace_id=?", (connector_id, ws)).fetchone()
    if row is None:
        raise VerificationError("not_found", "Connector not found", 404)
    entry = conn.execute("SELECT manifest_json FROM connector_catalog WHERE workspace_id=? AND entry_id=?", (ws, row["entry_id"])).fetchone()
    return row, json.loads(entry["manifest_json"]) if entry else {}


def binding_view(conn, ws, row):
    problems = binding_problems(conn, ws, row)
    return {"id": row["id"], "name": row["name"], "connector_id": row["connector_id"], "connector_name": row["connector_name"],
            "object": row["object"], "id_attribute": row["id_attribute"], "field": row["field"], "expected": row["expected"],
            "failure_values": json.loads(row["failure_values"]), "unknown_values": json.loads(row["unknown_values"]),
            "match_fields": json.loads(row["match_fields"]), "created_field": row["created_field"],
            "created_by": row["created_by"], "created_at": row["created_at"], "config_revision_at_binding": row["connector_config_revision"],
            "valid": not problems, "problems": problems}


def binding_problems(conn, ws, row):
    """Why this binding cannot support an independent claim right now. Empty means the connector's authority still matches."""
    connector = conn.execute("SELECT * FROM connector_instances WHERE id=? AND workspace_id=?", (row["connector_id"], ws)).fetchone()
    if connector is None:
        return ["connector_removed"]
    entry = conn.execute("SELECT manifest_json FROM connector_catalog WHERE workspace_id=? AND entry_id=?", (ws, connector["entry_id"])).fetchone()
    manifest = json.loads(entry["manifest_json"]) if entry else {}
    problems = cx.authority_problems(conn, connector, manifest)
    if "L3" not in json.loads(connector["granted_levels"]):
        problems.append("no_l3_grant")
    if not problems and cx.fingerprint(connector) != row["connector_fingerprint"]:
        problems.append("authority_changed_since_binding")
    return problems


def create_binding(conn, ws, principal, body):
    connector, manifest = _connector(conn, ws, body["connector_id"])
    problems = cx.authority_problems(conn, connector, manifest)
    if "L3" not in json.loads(connector["granted_levels"]):
        problems.append("no_l3_grant")
    if problems:
        raise VerificationError("connector_not_authorized_for_verification", "The connector cannot support a binding now: " + ", ".join(problems), 409)
    if body["object"] not in ((manifest.get("verification") or {}).get("objects") or {}):
        raise VerificationError("object_not_declared", "The connector's verification contract does not declare this object")
    if conn.execute("SELECT 1 FROM verification_bindings WHERE workspace_id=? AND name=?", (ws, body["name"])).fetchone():
        raise VerificationError("name_taken", "A binding with this name exists", 409)
    bid = new_id("vbind")
    with tx(conn):
        conn.execute("INSERT INTO verification_bindings(id,workspace_id,name,connector_id,connector_name,object,id_attribute,field,expected,failure_values,"
                     "unknown_values,connector_fingerprint,connector_config_revision,created_by,created_at,match_fields,created_field) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (bid, ws, body["name"], connector["id"], connector["name"], body["object"], body["id_attribute"], body["field"], body["expected"],
                      json.dumps(body.get("failure_values") or list(DEFAULT_FAILURE)), json.dumps(body.get("unknown_values") or list(DEFAULT_UNKNOWN)),
                      cx.fingerprint(connector), connector["config_revision"], principal.key_id, now_iso(),
                      json.dumps(body.get("match_fields") or {}, sort_keys=True), body.get("created_field")))
    return get_binding(conn, ws, bid)


def get_binding_row(conn, ws, binding_id):
    row = conn.execute("SELECT * FROM verification_bindings WHERE id=? AND workspace_id=?", (binding_id, ws)).fetchone()
    if row is None:
        raise VerificationError("not_found", "Binding not found", 404)
    return row


def get_binding(conn, ws, binding_id):
    return binding_view(conn, ws, get_binding_row(conn, ws, binding_id))


def list_bindings(conn, ws):
    return [binding_view(conn, ws, r) for r in conn.execute("SELECT * FROM verification_bindings WHERE workspace_id=? ORDER BY name", (ws,)).fetchall()]


def delete_binding(conn, ws, binding_id):
    get_binding_row(conn, ws, binding_id)
    with tx(conn):
        conn.execute("DELETE FROM verification_bindings WHERE id=? AND workspace_id=?", (binding_id, ws))


def read_and_record(conn, ws, binding_row, trace_id, trace_watermark, identifier, providers, *, plan_id=None, step_id=None):
    """One authorized read-only read through the binding's connector, recorded as a new immutable evidence row.

    Refuses (and records nothing) when the binding no longer matches the connector's authority. Never retries, writes or repeats an
    operation: the provider contract is GET/HEAD only, and the read is a single request."""
    problems = binding_problems(conn, ws, binding_row)
    if problems:
        raise VerificationError("binding_not_valid", "The binding's connector authority is not current: " + ", ".join(problems), 409)
    connector, _ = _connector(conn, ws, binding_row["connector_id"])
    provider = providers.get(binding_row["connector_name"])
    status, state_value, reason, classification, account, environment = "unavailable", None, None, None, None, None
    match = None
    if provider is None:
        reason = "provider_not_available"
    else:
        identity = provider.identity()
        account, environment = identity.get("provider_account"), identity.get("environment")
        if not identity.get("account_verified"):
            reason = provider.status().get("reason") or "provider_authority_unverified"
        else:
            result = provider.get(binding_row["object"], identifier)
            if result["status"] == "ok":
                data = _field(result["data"], binding_row["field"])
                status, state_value = "ok", None if data is None else str(data)
                classification = classify(state_value, binding_row["expected"], json.loads(binding_row["failure_values"]), json.loads(binding_row["unknown_values"]))
                match = _match(conn, ws, trace_id, binding_row, result["data"])
                if match["different"]:
                    classification, reason = "different_object", "does_not_match_trace: " + ", ".join(match["different"])
                elif match["missing"]:
                    classification, reason = "unknown", "cannot_compare_with_trace: " + ", ".join(match["missing"])
            elif result["status"] == "not_found":
                status, classification = "not_found", "absent"
            else:
                reason = result["reason"] or "provider_unavailable"
    row = {"id": new_id("vev"), "workspace_id": ws, "trace_id": trace_id, "trace_watermark": trace_watermark, "binding_id": binding_row["id"],
           "connector_id": connector["id"], "connector_fingerprint": cx.fingerprint(connector), "connector_config_revision": connector["config_revision"],
           "provider_account": account, "provider_environment": environment, "object": binding_row["object"], "identifier": identifier, "status": status,
           "state_value": state_value, "classification": classification, "reason": reason, "observed_at": now_iso(), "plan_id": plan_id,
           "step_id": step_id, "match_result": None if match is None else json.dumps(match, sort_keys=True)}
    row["evidence_hash"] = sha256_json(_body(row))
    key = _key()
    row["seal"] = _seal(row, key) if key else None
    with tx(conn):
        conn.execute(f"INSERT INTO verification_evidence({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
    return evidence_view(conn.execute("SELECT * FROM verification_evidence WHERE id=?", (row["id"],)).fetchone())


def evidence_view(row):
    trusted, kind = _integrity(row)
    return {"id": row["id"], "evidence_class": "verification_read", "trace_id": row["trace_id"], "trace_watermark": row["trace_watermark"],
            "binding_id": row["binding_id"], "connector_id": row["connector_id"], "connector_fingerprint": row["connector_fingerprint"],
            "connector_config_revision": row["connector_config_revision"], "provider_account": row["provider_account"],
            "provider_environment": row["provider_environment"], "object": row["object"], "identifier": row["identifier"], "status": row["status"],
            "state_value": row["state_value"], "classification": row["classification"], "reason": row["reason"], "observed_at": row["observed_at"],
            "plan_id": row["plan_id"], "step_id": row["step_id"], "match": json.loads(row["match_result"]) if row["match_result"] else None,
            "integrity": trusted, "integrity_kind": kind}


def latest_evidence(conn, ws, trace_id, binding_id):
    row = conn.execute("SELECT * FROM verification_evidence WHERE workspace_id=? AND trace_id=? AND binding_id=? ORDER BY observed_at DESC, id DESC LIMIT 1",
                       (ws, trace_id, binding_id)).fetchone()
    return evidence_view(row) if row else None


def list_evidence(conn, ws, trace_id):
    return [evidence_view(r) for r in conn.execute("SELECT * FROM verification_evidence WHERE workspace_id=? AND trace_id=? ORDER BY observed_at, id",
                                                    (ws, trace_id)).fetchall()]
