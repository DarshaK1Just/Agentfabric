"""Connector catalog and instances.

Five counts are kept separate because each proves something different:
  discoverable     manifests imported into the catalog (a catalog entry is not a working connector)
  schema_valid     manifests that pass the versioned contract
  authenticated    instances whose credential the endpoint accepted (only for schemes that need one)
  executed         instances that completed a real exchange with their endpoint
  verified         instances whose read-only verification contract was bound to a provider-verified account
Observation never confers authority: levels above L1 are granted explicitly and only when their evidence exists.
"""
import json

from ..connectors import CAPABILITY_LEVELS, manifest_digest, validate
from ..connectors import kit
from ..connectors.manifest import highest_declared
from ..connectors.verify import ReadOnlyHttpProvider
from .auth import Principal, create_key
from .db import tx
from .util import new_id, now_iso

MAX_IMPORT = 5000
NOT_GRANTABLE = {"L4": "Reproduction needs a trusted harness bound to this connector; none is registered in this build.",
                 "L5": "Governance needs a policy engine bound to this connector; none is registered in this build."}


class ConnectorError(Exception):
    def __init__(self, code, message, status=422):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def import_catalog(conn, workspace_id, entries):
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_IMPORT:
        raise ConnectorError("invalid_import", f"Import 1 to {MAX_IMPORT} manifests at a time")
    now, results, seen = now_iso(), [], set()
    with tx(conn):
        for index, entry in enumerate(entries):
            problems = validate(entry)
            entry_id = entry.get("id") if isinstance(entry, dict) else None
            if entry_id in seen:
                problems = problems + [{"path": "id", "code": "duplicate_id", "message": "Duplicate id in this import"}]
            if not isinstance(entry_id, str) or len(entry_id) > 80:
                results.append({"index": index, "id": None, "status": "invalid", "problems": problems})
                continue
            seen.add(entry_id)
            status = "invalid" if problems else "schema_valid"
            conn.execute(
                "INSERT INTO connector_catalog(workspace_id,entry_id,version,mechanism,category,manifest_json,manifest_digest,status,problems_json,imported_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(workspace_id,entry_id) DO UPDATE SET version=excluded.version, mechanism=excluded.mechanism, "
                "category=excluded.category, manifest_json=excluded.manifest_json, manifest_digest=excluded.manifest_digest, status=excluded.status, "
                "problems_json=excluded.problems_json, imported_at=excluded.imported_at",
                (workspace_id, entry_id, str(entry.get("version", ""))[:40], str(entry.get("mechanism", ""))[:40], str(entry.get("category", ""))[:40],
                 json.dumps(entry, sort_keys=True), manifest_digest(entry), status, json.dumps(problems[:20]), now))
            results.append({"index": index, "id": entry_id, "status": status, "problems": problems[:20]})
    return {"results": results, "counts": counts(conn, workspace_id)}


def counts(conn, workspace_id):
    one = lambda sql, *a: conn.execute(sql, (workspace_id, *a)).fetchone()[0]
    return {"discoverable": one("SELECT COUNT(*) FROM connector_catalog WHERE workspace_id=?"),
            "schema_valid": one("SELECT COUNT(*) FROM connector_catalog WHERE workspace_id=? AND status='schema_valid'"),
            "connected": one("SELECT COUNT(*) FROM connector_instances WHERE workspace_id=? AND status='connected'"),
            "authenticated": one("SELECT COUNT(*) FROM connector_instances WHERE workspace_id=? AND authenticated_at IS NOT NULL AND status='connected'"),
            "executed": one("SELECT COUNT(*) FROM connector_instances WHERE workspace_id=? AND exchange_count>0"),
            "verified": one("SELECT COUNT(*) FROM connector_instances WHERE workspace_id=? AND verified_level IS NOT NULL"),
            "note": "A catalog entry is not a working connector: only the last four counts reflect real exchanges."}


def list_catalog(conn, workspace_id, *, status=None, category=None, mechanism=None, q=None, limit=100):
    sql, args = "SELECT * FROM connector_catalog WHERE workspace_id=?", [workspace_id]
    for column, value in (("status", status), ("category", category), ("mechanism", mechanism)):
        if value:
            sql, args = sql + f" AND {column}=?", args + [value]
    if q:
        sql, args = sql + " AND entry_id LIKE ?", args + ["%" + q.replace("%", "").replace("_", "") + "%"]
    rows = conn.execute(sql + " ORDER BY entry_id LIMIT ?", args + [limit]).fetchall()
    return [{"id": r["entry_id"], "version": r["version"], "mechanism": r["mechanism"], "category": r["category"], "status": r["status"],
             "problems": json.loads(r["problems_json"]), "manifest_digest": r["manifest_digest"]} for r in rows]


def _entry(conn, workspace_id, entry_id):
    row = conn.execute("SELECT * FROM connector_catalog WHERE workspace_id=? AND entry_id=?", (workspace_id, entry_id)).fetchone()
    if row is None:
        raise ConnectorError("not_found", "Catalog entry not found", 404)
    return row


def _instance(conn, workspace_id, instance_id):
    row = conn.execute("SELECT * FROM connector_instances WHERE id=? AND workspace_id=?", (instance_id, workspace_id)).fetchone()
    if row is None:
        raise ConnectorError("not_found", "Connector not found", 404)
    return row


def view(row, manifest=None):
    manifest = manifest or {}
    state = kit.credential_state((manifest.get("auth") or {}).get("rotation_days"),
                                 _epoch(row["credential_set_at"])) if row["credential_set_at"] else None
    return {"id": row["id"], "entry_id": row["entry_id"], "name": row["name"], "base_url": row["base_url"], "status": row["status"],
            "mechanism": manifest.get("mechanism"), "declared_level": highest_declared(manifest) if manifest else None,
            "granted_levels": json.loads(row["granted_levels"]), "credential_configured": row["ciphertext"] is not None,
            "credential_state": state, "authenticated": row["authenticated_at"] is not None,
            "executed": row["exchange_count"] > 0, "exchange_count": row["exchange_count"], "records_observed": row["records_observed"],
            "verified_level": row["verified_level"], "health": json.loads(row["health_json"]) if row["health_json"] else None,
            "last_check_at": row["last_check_at"], "created_at": row["created_at"],
            "verification": json.loads(row["verification_json"]) if row["verification_json"] else None}


def _epoch(stamp):
    from datetime import datetime
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def create_instance(conn, workspace_id, body, *, vault, policy):
    entry = _entry(conn, workspace_id, body["entry_id"])
    if entry["status"] != "schema_valid":
        raise ConnectorError("entry_not_valid", "Only schema-valid catalog entries can be configured", 409)
    manifest = json.loads(entry["manifest_json"])
    base_url = body.get("base_url") or (manifest.get("endpoint") or {}).get("base_url")
    if manifest.get("mechanism") == "webhook":
        base_url = ""  # inbound only: AgentFabric never connects out, so there is no egress to check
    else:
        if not base_url:
            raise ConnectorError("base_url_required", "Provide base_url (the manifest declares none)")
        try:
            policy.check(base_url)
        except kit.EgressDenied as exc:
            raise ConnectorError(exc.code, str(exc)) from None
    if conn.execute("SELECT 1 FROM connector_instances WHERE workspace_id=? AND name=?", (workspace_id, body["name"])).fetchone():
        raise ConnectorError("name_taken", "A connector with this name exists", 409)
    scheme = (manifest.get("auth") or {}).get("scheme", "none")
    credential = body.get("credential")
    if scheme in ("none",) and credential:
        raise ConnectorError("credential_not_needed", "This connector declares no authentication")
    if scheme == "hmac_webhook" and not credential:
        raise ConnectorError("credential_required", "A webhook connector needs a signing secret (credential)")
    key_id = blob = stamp = None
    instance_id = new_id("cnx")
    if credential:
        if vault is None:
            raise ConnectorError("secrets_unconfigured", "Secret storage is not configured on this deployment", 503)
        key_id, blob = vault.encrypt(workspace_id, f"connector:{instance_id}", credential)
        stamp = now_iso()
    ingest_connection = ingest_key = None
    if manifest.get("mechanism") == "webhook":  # events arrive through the ordinary ingest path, bound to their own connection
        ingest_connection = new_id("conn")
        ingest_key, _ = create_key(conn, workspace_id, "ingest", f"ingest:connector:{body['name']}", connection_id=ingest_connection)
    with tx(conn):
        if ingest_connection:
            conn.execute("INSERT INTO connections(id,workspace_id,kind,name,status,capabilities_json,ingest_key_id,created_at) VALUES (?,?,?,?,?,?,?,?)",
                         (ingest_connection, workspace_id, "python_sdk", f"connector:{body['name']}", "awaiting_events", "{}", ingest_key, now_iso()))
        conn.execute("INSERT INTO connector_instances(id,workspace_id,entry_id,name,base_url,expected_account,expected_environment,key_id,ciphertext,"
                     "credential_set_at,created_at,ingest_connection_id,ingest_key_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (instance_id, workspace_id, entry["entry_id"], body["name"], base_url.rstrip("/"), body.get("expected_account"),
                      body.get("expected_environment"), key_id, blob, stamp, now_iso(), ingest_connection, ingest_key))
    return view(_instance(conn, workspace_id, instance_id), manifest)


def _needs_credential(manifest):
    return (manifest.get("auth") or {}).get("scheme", "none") != "none"


def _client(row, manifest, vault, policy, *, methods=kit.READ_METHODS):
    secret = None
    if row["ciphertext"] is not None:
        if vault is None:
            raise ConnectorError("secrets_unconfigured", "Secret storage is not configured on this deployment", 503)
        secret = vault.decrypt(row["workspace_id"], f"connector:{row['id']}", row["key_id"], row["ciphertext"])
    limits = manifest.get("limits")
    client = kit.HttpClient(row["base_url"], policy=policy, headers=kit.auth_headers((manifest.get("auth") or {}).get("scheme"), secret),
                            rate=kit.RateLimiter(limits["rate_per_s"], limits.get("burst", 1)) if limits else None,
                            retry=kit.RetryPolicy.from_manifest(manifest), allowed_methods=methods)
    return client, secret


def check(conn, workspace_id, instance_id, *, vault, policy):
    row = _instance(conn, workspace_id, instance_id)
    manifest = json.loads(_entry(conn, workspace_id, row["entry_id"])["manifest_json"])
    client, secret = _client(row, manifest, vault, policy)
    result = kit.health_check(client, manifest.get("health"))
    result["message"] = kit.redact(result.get("message", ""), secret)
    # A health endpoint is often public, so a passing check proves reachability, not that the credential was accepted.
    # Authentication is recorded only by a check the manifest says needs the credential, or by an authenticated read (pull/verify).
    needs_auth = (manifest.get("auth") or {}).get("scheme", "none") != "none" and bool((manifest.get("health") or {}).get("requires_auth"))
    stamp = now_iso()
    expired = bool(row["credential_set_at"]) and kit.credential_state((manifest.get("auth") or {}).get("rotation_days"),
                                                                       _epoch(row["credential_set_at"])) == "expired"
    if expired and result["ok"]:
        result = {**result, "ok": False, "stage": "credential", "code": "credential_expired", "message": "The credential is past its rotation window"}
    with tx(conn):
        conn.execute("UPDATE connector_instances SET status=?, health_json=?, last_check_at=?, authenticated_at=?, "
                     "exchange_count=exchange_count+? WHERE id=?",
                     ("connected" if result["ok"] else "failing", json.dumps(result), stamp,
                      stamp if result["ok"] and needs_auth else (row["authenticated_at"] if result["ok"] else None),
                      1 if result["ok"] else 0, instance_id))
        if result["ok"] and row["first_exchange_at"] is None:
            conn.execute("UPDATE connector_instances SET first_exchange_at=? WHERE id=?", (stamp, instance_id))
    return view(_instance(conn, workspace_id, instance_id), manifest)


def pull(conn, workspace_id, instance_id, *, vault, policy, max_items=1000):
    """L1 Observe: read the manifest's observe endpoint across pages and count what was read. Nothing is stored as evidence
    and nothing is written to the endpoint."""
    row = _instance(conn, workspace_id, instance_id)
    manifest = json.loads(_entry(conn, workspace_id, row["entry_id"])["manifest_json"])
    spec = manifest.get("observe")
    if not spec:
        raise ConnectorError("no_observe_endpoint", "The manifest declares no observe endpoint", 409)
    client, secret = _client(row, manifest, vault, policy)
    pagination = manifest.get("pagination") or {"style": "none"}
    problem = {}

    def fetch(query):
        response = client.request(spec.get("method", "GET"), spec["path"], query)
        if response.status in (401, 403):
            problem.update(code="credential_rejected")
            return []
        if response.status != 200:
            problem.update(code="unexpected_status", http_status=response.status)
            return []
        return response.json()

    try:
        total = sum(1 for _ in kit.paginate(fetch, pagination["style"], max_items=max_items,
                                            **{k: v for k, v in pagination.items() if k in ("cursor_param", "cursor_field", "items_field", "offset_param", "limit_param", "page_size", "page_param")}))
    except (kit.EgressDenied, kit.ConnectionFailure) as exc:
        raise ConnectorError(getattr(exc, "code", "unreachable"), kit.redact(str(exc), secret), 502) from None
    except ValueError:
        raise ConnectorError("unreadable_response", "The endpoint returned something that is not JSON", 502) from None
    if problem:
        raise ConnectorError(problem["code"], "The observe request failed", 502)
    stamp = now_iso()
    with tx(conn):
        conn.execute("UPDATE connector_instances SET exchange_count=exchange_count+?, records_observed=records_observed+?, "
                     "first_exchange_at=COALESCE(first_exchange_at,?), authenticated_at=CASE WHEN ?=1 THEN ? ELSE authenticated_at END WHERE id=?",
                     (client.requests, total, stamp, 1 if _needs_credential(manifest) else 0, stamp, instance_id))
    out = view(_instance(conn, workspace_id, instance_id), manifest)
    out["pulled"] = total
    return out


def verify_probe(conn, workspace_id, instance_id, *, vault, policy):
    """L3 Verify: bind the read-only contract to the provider's own statement of whose credential this is."""
    row = _instance(conn, workspace_id, instance_id)
    manifest = json.loads(_entry(conn, workspace_id, row["entry_id"])["manifest_json"])
    if "verification" not in manifest:
        raise ConnectorError("l3_not_declared", "The manifest does not declare a verification contract", 409)
    client, secret = _client(row, manifest, vault, policy)
    provider = ReadOnlyHttpProvider(row["name"], manifest["verification"], client, expected_account=row["expected_account"],
                                    expected_environment=row["expected_environment"])
    authority = provider.authority()
    result = {"authority": authority, "read_only": True, "objects": sorted(manifest["verification"]["objects"]), "checked_at": now_iso()}
    ok = authority["state"] == "verified"
    with tx(conn):
        conn.execute("UPDATE connector_instances SET verified_level=?, verified_at=?, verification_json=?, "
                     "authenticated_at=CASE WHEN ?=1 THEN ? ELSE authenticated_at END WHERE id=?",
                     ("L3" if ok else None, now_iso() if ok else None, json.dumps(result),
                      1 if ok and _needs_credential(manifest) else 0, now_iso(), instance_id))
    return view(_instance(conn, workspace_id, instance_id), manifest)


def grant(conn, workspace_id, instance_id, level):
    """Raise the authority granted to an instance. Each level needs its own evidence; none follows from observation."""
    row = _instance(conn, workspace_id, instance_id)
    manifest = json.loads(_entry(conn, workspace_id, row["entry_id"])["manifest_json"])
    if level not in CAPABILITY_LEVELS:
        raise ConnectorError("invalid_level", "Unknown capability level")
    declared = highest_declared(manifest)
    if declared is None or CAPABILITY_LEVELS.index(level) > CAPABILITY_LEVELS.index(declared):
        raise ConnectorError("not_declared", f"The manifest does not declare {level}", 409)
    granted = json.loads(row["granted_levels"])
    if CAPABILITY_LEVELS.index(level) > len(granted):
        raise ConnectorError("level_gap", f"Grant {CAPABILITY_LEVELS[len(granted)]} first", 409)
    if level in NOT_GRANTABLE:
        raise ConnectorError("blocked", NOT_GRANTABLE[level], 409)
    if level == "L2" and row["exchange_count"] < 1:
        raise ConnectorError("evidence_required", "L2 needs at least one completed exchange with the endpoint", 409)
    if level == "L3" and row["verified_level"] != "L3":
        raise ConnectorError("evidence_required", "L3 needs a passed verification probe (POST /v1/connectors/{id}/verify)", 409)
    if level not in granted:
        granted.append(level)
        with tx(conn):
            conn.execute("UPDATE connector_instances SET granted_levels=? WHERE id=?", (json.dumps(granted), instance_id))
    return view(_instance(conn, workspace_id, instance_id), manifest)


def verifier_providers(conn, workspace_id, *, vault, policy, taken=()):
    """Read-only providers this workspace's connectors contribute to evaluation. Only instances that were granted L3 *and*
    passed the authority probe appear; a name already used by a built-in provider is never overridden."""
    found = {}
    rows = conn.execute("SELECT * FROM connector_instances WHERE workspace_id=? AND verified_level='L3'", (workspace_id,)).fetchall()
    for row in rows:
        if "L3" not in json.loads(row["granted_levels"]) or row["name"] in taken or row["name"] in found:
            continue
        entry = conn.execute("SELECT manifest_json FROM connector_catalog WHERE workspace_id=? AND entry_id=?", (workspace_id, row["entry_id"])).fetchone()
        if entry is None:
            continue
        manifest = json.loads(entry["manifest_json"])
        if "verification" not in manifest:
            continue
        try:
            client, _ = _client(row, manifest, vault, policy)
        except ConnectorError:
            continue
        found[row["name"]] = ReadOnlyHttpProvider(row["name"], manifest["verification"], client, expected_account=row["expected_account"],
                                                  expected_environment=row["expected_environment"])
    return found


def list_instances(conn, workspace_id):
    out = []
    for row in conn.execute("SELECT * FROM connector_instances WHERE workspace_id=? ORDER BY name", (workspace_id,)).fetchall():
        entry = conn.execute("SELECT manifest_json FROM connector_catalog WHERE workspace_id=? AND entry_id=?", (workspace_id, row["entry_id"])).fetchone()
        out.append(view(row, json.loads(entry["manifest_json"]) if entry else None))
    return out


def get_instance(conn, workspace_id, instance_id):
    row = _instance(conn, workspace_id, instance_id)
    entry = conn.execute("SELECT manifest_json FROM connector_catalog WHERE workspace_id=? AND entry_id=?", (workspace_id, row["entry_id"])).fetchone()
    return view(row, json.loads(entry["manifest_json"]) if entry else None)


def _path(document, expr):
    """``$.a.b`` reads a field; anything else is a literal. Missing fields yield None."""
    if not isinstance(expr, str) or not expr.startswith("$."):
        return expr
    for part in expr[2:].split("."):
        if not isinstance(document, dict) or part not in document:
            return None
        document = document[part]
    return document


def receive_webhook(conn, instance_id, body, signature, *, vault, ingest):
    """Signed inbound events (n8n, generic automation). The signature is the only credential: the route is public, the
    instance id is unguessable, and the HMAC over the exact bytes is checked before anything is parsed."""
    row = conn.execute("SELECT * FROM connector_instances WHERE id=?", (instance_id,)).fetchone()
    entry = conn.execute("SELECT manifest_json FROM connector_catalog WHERE workspace_id=? AND entry_id=?",
                         (row["workspace_id"], row["entry_id"])).fetchone() if row else None
    manifest = json.loads(entry["manifest_json"]) if entry else {}
    if row is None or "webhook" not in manifest or row["ciphertext"] is None or vault is None:
        raise ConnectorError("not_found", "Not found", 404)
    secret = vault.decrypt(row["workspace_id"], f"connector:{row['id']}", row["key_id"], row["ciphertext"])
    if not kit.hmac_valid(secret, body, signature):
        raise ConnectorError("invalid_signature", "The signature does not match", 401)
    try:
        document = json.loads(body.decode("utf-8"))
    except ValueError:
        raise ConnectorError("invalid_json", "The body is not JSON") from None
    items = document if isinstance(document, list) else [document]
    if not 1 <= len(items) <= 100 or not all(isinstance(i, dict) for i in items):
        raise ConnectorError("invalid_payload", "Send one JSON object or a list of up to 100")
    mapping, events = manifest["webhook"]["mapping"], []
    from .schemas import IngestEvent
    for item in items:
        candidate = {"execution_id": _path(item, mapping["execution_id"]), "event_id": _path(item, mapping["event_id"]),
                     "kind": _path(item, mapping["kind"]), "occurred_at": _path(item, mapping.get("occurred_at", "$.occurred_at")) or now_iso(),
                     "agent": _path(item, mapping.get("agent")) or row["name"], "revision": _path(item, mapping.get("revision")),
                     "payload": {"source": "webhook", "connector": row["name"], "body": item}}
        try:
            events.append(IngestEvent(**{k: v for k, v in candidate.items() if v is not None}).model_dump())
        except Exception:
            raise ConnectorError("mapping_failed", "The payload does not satisfy the declared event mapping") from None
    principal = Principal(workspace_id=row["workspace_id"], key_id=row["ingest_key_id"], role="ingest")
    result = ingest(conn, principal, events)
    stamp = now_iso()
    with tx(conn):
        conn.execute("UPDATE connector_instances SET status='connected', authenticated_at=?, exchange_count=exchange_count+1, "
                     "records_observed=records_observed+?, first_exchange_at=COALESCE(first_exchange_at,?) WHERE id=?",
                     (stamp, len(events), stamp, instance_id))
    return result
