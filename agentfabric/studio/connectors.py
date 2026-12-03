"""Connector catalog and instances.

Five counts are kept separate because each proves something different:
  discoverable     manifests imported into the catalog (a catalog entry is not a working connector)
  schema_valid     manifests that pass the versioned contract
  authenticated    instances whose credential the endpoint accepted (only for schemes that need one)
  executed         instances that completed a real exchange with their endpoint
  verified         instances whose read-only verification contract was bound to a provider-verified account
Observation never confers authority: levels above L1 are granted explicitly and only when their evidence exists.

Authority is bound to what was verified. An instance carries a fingerprint over (manifest digest, endpoint, credential
revision, expected account and environment). Verification records that fingerprint and the account/environment the provider
reported. Any change to those inputs, or a re-import of a different manifest, **invalidates** the instance: grants fall back to
L1, verification and authentication are cleared, and the change is recorded in ``connector_invalidations``. A connector is
usable as a verifier only while its fingerprint still equals the verified one, its credential is not expired, and the
provider still reports the account and environment that were verified.

``executed`` means a data exchange completed (a pull or a signed webhook delivery), not that a health check passed.
"""
import json
import re
import time

from ..connectors import CAPABILITY_LEVELS, manifest_digest, validate
from ..connectors import kit
from ..connectors.manifest import highest_declared
from ..connectors.verify import ReadOnlyHttpProvider
from .auth import Principal, create_key
from .db import tx
from .util import canonical_json, new_id, now_iso, redact, sha256_json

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
            old = conn.execute("SELECT manifest_digest FROM connector_catalog WHERE workspace_id=? AND entry_id=?", (workspace_id, entry_id)).fetchone()
            digest = manifest_digest(entry)
            if old is not None and old["manifest_digest"] != digest:
                for inst in conn.execute("SELECT * FROM connector_instances WHERE workspace_id=? AND entry_id=?", (workspace_id, entry_id)).fetchall():
                    _invalidate(conn, inst, "manifest_changed", now)
                    conn.execute("UPDATE connector_instances SET manifest_digest=? WHERE id=?", (digest, inst["id"]))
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
            "executed": one("SELECT COUNT(*) FROM connector_instances WHERE workspace_id=? AND observe_exchanges>0"),
            "verified": one("SELECT COUNT(*) FROM connector_instances WHERE workspace_id=? AND verified_level IS NOT NULL"),
            "note": "A catalog entry is not a working connector. connected = a health check passed; executed = a data exchange (pull or webhook) completed."}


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


def _epoch(stamp):
    from datetime import datetime
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def fingerprint(row):
    """What a verification is bound to. Changing any of these makes earlier verification and grants meaningless."""
    return sha256_json({"manifest": row["manifest_digest"], "base_url": row["base_url"], "credential_revision": row["credential_revision"],
                        "expected_account": row["expected_account"], "expected_environment": row["expected_environment"]})


def credential_expired(row, manifest):
    return bool(row["credential_set_at"]) and kit.credential_state(
        (manifest.get("auth") or {}).get("rotation_days"), _epoch(row["credential_set_at"])) == "expired"


def authority_problems(conn, row, manifest):
    """Why this instance may not currently act as a verifier. Empty means its verification still applies."""
    problems = []
    entry = conn.execute("SELECT manifest_digest FROM connector_catalog WHERE workspace_id=? AND entry_id=?",
                         (row["workspace_id"], row["entry_id"])).fetchone()
    if entry is None or entry["manifest_digest"] != row["manifest_digest"]:
        problems.append("manifest_changed")
    if credential_expired(row, manifest):
        problems.append("credential_expired")
    if row["verified_level"] != "L3":
        problems.append("not_verified")
    elif row["bound_fingerprint"] != fingerprint(row):
        problems.append("configuration_changed_since_verification")
    return problems


def _invalidate(conn, row, reason, now):
    """Drop everything a change makes untrue. Must run inside a transaction. History stays in ``connector_invalidations``."""
    conn.execute("INSERT INTO connector_invalidations(id,workspace_id,connector_id,at,reason,from_revision,to_revision,previous_granted,"
                 "previous_verified_level) VALUES (?,?,?,?,?,?,?,?,?)",
                 (new_id("inv"), row["workspace_id"], row["id"], now, reason, row["config_revision"], row["config_revision"] + 1,
                  row["granted_levels"], row["verified_level"]))
    conn.execute("UPDATE connector_instances SET status='configured', granted_levels='[\"L1\"]', verified_level=NULL, verified_at=NULL, "
                 "verification_json=NULL, bound_fingerprint=NULL, bound_account=NULL, bound_environment=NULL, authenticated_at=NULL, "
                 "health_json=NULL, exchange_count=0, observe_exchanges=0, first_exchange_at=NULL, pull_checkpoint=NULL, "
                 "config_revision=config_revision+1 WHERE id=?", (row["id"],))


def view(row, manifest=None, conn=None):
    manifest = manifest or {}
    state = kit.credential_state((manifest.get("auth") or {}).get("rotation_days"),
                                 _epoch(row["credential_set_at"])) if row["credential_set_at"] else None
    problems = authority_problems(conn, row, manifest) if conn is not None else None
    granted = json.loads(row["granted_levels"])
    return {"id": row["id"], "entry_id": row["entry_id"], "name": row["name"], "base_url": row["base_url"], "status": row["status"],
            "mechanism": manifest.get("mechanism"), "declared_level": highest_declared(manifest) if manifest else None,
            "granted_levels": granted, "credential_configured": row["ciphertext"] is not None,
            "credential_state": state, "authenticated": row["authenticated_at"] is not None,
            "executed": row["observe_exchanges"] > 0, "exchange_count": row["exchange_count"],
            "records_observed": row["records_observed"], "verified_level": row["verified_level"],
            "health": json.loads(row["health_json"]) if row["health_json"] else None,
            "last_check_at": row["last_check_at"], "created_at": row["created_at"],
            "verification": json.loads(row["verification_json"]) if row["verification_json"] else None,
            "config_revision": row["config_revision"], "credential_revision": row["credential_revision"],
            "manifest_digest": row["manifest_digest"], "bound_account": row["bound_account"], "bound_environment": row["bound_environment"],
            "authority": None if problems is None else {"valid_as_verifier": not problems and "L3" in granted, "problems": problems},
            "pull_resumable": row["pull_checkpoint"] is not None}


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
                     "credential_set_at,created_at,ingest_connection_id,ingest_key_id,manifest_digest,credential_revision) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (instance_id, workspace_id, entry["entry_id"], body["name"], base_url.rstrip("/"), body.get("expected_account"),
                      body.get("expected_environment"), key_id, blob, stamp, now_iso(), ingest_connection, ingest_key,
                      entry["manifest_digest"], 1 if credential else 0))
    return view(_instance(conn, workspace_id, instance_id), manifest, conn)


def update_instance(conn, workspace_id, instance_id, body, *, vault, policy):
    """Change endpoint, credential or expected authority. Any real change invalidates verification and grants."""
    row = _instance(conn, workspace_id, instance_id)
    entry = _entry(conn, workspace_id, row["entry_id"])
    manifest = json.loads(entry["manifest_json"])
    changes = []
    base_url = row["base_url"]
    if body.get("base_url") is not None and manifest.get("mechanism") != "webhook":
        try:
            policy.check(body["base_url"])
        except kit.EgressDenied as exc:
            raise ConnectorError(exc.code, str(exc)) from None
        if body["base_url"].rstrip("/") != base_url:
            base_url = body["base_url"].rstrip("/")
            changes.append("endpoint_changed")
    expected_account, expected_environment = row["expected_account"], row["expected_environment"]
    if body.get("expected_account") is not None and body["expected_account"] != expected_account:
        expected_account = body["expected_account"]
        changes.append("expected_account_changed")
    if body.get("expected_environment") is not None and body["expected_environment"] != expected_environment:
        expected_environment = body["expected_environment"]
        changes.append("expected_environment_changed")
    key_id, blob, stamp, revision = row["key_id"], row["ciphertext"], row["credential_set_at"], row["credential_revision"]
    if body.get("credential") is not None:
        if (manifest.get("auth") or {}).get("scheme", "none") == "none":
            raise ConnectorError("credential_not_needed", "This connector declares no authentication")
        if vault is None:
            raise ConnectorError("secrets_unconfigured", "Secret storage is not configured on this deployment", 503)
        key_id, blob = vault.encrypt(workspace_id, f"connector:{instance_id}", body["credential"])
        stamp, revision = now_iso(), revision + 1
        changes.append("credential_rotated")
    if not changes:
        return view(row, manifest, conn)
    now = now_iso()
    with tx(conn):
        _invalidate(conn, row, "+".join(changes), now)
        conn.execute("UPDATE connector_instances SET base_url=?, expected_account=?, expected_environment=?, key_id=?, ciphertext=?, "
                     "credential_set_at=?, credential_revision=? WHERE id=?",
                     (base_url, expected_account, expected_environment, key_id, blob, stamp, revision, instance_id))
    return view(_instance(conn, workspace_id, instance_id), manifest, conn)


def invalidations(conn, workspace_id, instance_id):
    _instance(conn, workspace_id, instance_id)
    return [{"at": r["at"], "reason": r["reason"], "from_revision": r["from_revision"], "to_revision": r["to_revision"],
             "previous_granted": json.loads(r["previous_granted"]), "previous_verified_level": r["previous_verified_level"]}
            for r in conn.execute("SELECT * FROM connector_invalidations WHERE workspace_id=? AND connector_id=? ORDER BY at, id",
                                  (workspace_id, instance_id)).fetchall()]


def _needs_credential(manifest):
    return (manifest.get("auth") or {}).get("scheme", "none") != "none"


def _client(row, manifest, vault, policy, *, methods=kit.READ_METHODS):
    if credential_expired(row, manifest):
        raise ConnectorError("credential_expired", "The credential is past its rotation window; rotate it", 409)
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
    stamp = now_iso()
    if credential_expired(row, manifest):  # an expired credential is never sent
        result = {"ok": False, "stage": "credential", "code": "credential_expired", "message": "The credential is past its rotation window", "elapsed_ms": 0}
        secret = None
    else:
        client, secret = _client(row, manifest, vault, policy)
        result = kit.health_check(client, manifest.get("health"))
        result["message"] = kit.redact(result.get("message", ""), secret)
    # A health endpoint is often public, so a passing check proves reachability, not that the credential was accepted.
    needs_auth = _needs_credential(manifest) and bool((manifest.get("health") or {}).get("requires_auth"))
    with tx(conn):
        conn.execute("UPDATE connector_instances SET status=?, health_json=?, last_check_at=?, authenticated_at=?, "
                     "exchange_count=exchange_count+? WHERE id=?",
                     ("connected" if result["ok"] else "failing", json.dumps(result), stamp,
                      stamp if result["ok"] and needs_auth else (row["authenticated_at"] if result["ok"] else None),
                      1 if result["ok"] else 0, instance_id))
    return view(_instance(conn, workspace_id, instance_id), manifest, conn)


RECORD_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,127}$")
MAX_RECORD_BYTES = 64 * 1024


def normalize_record(item, mapping):
    """One external record to ``(key, redacted_record, hash)`` or ``(None, reason, None)``. The hash covers the redacted content and
    the key, so identical content is deduplicated and a changed record is a new, separately stored version."""
    if not isinstance(item, dict):
        return None, "not_an_object", None
    key = _path(item, mapping["key"])
    if key is None or not RECORD_KEY.match(str(key)):
        return None, "invalid_key", None
    cleaned, _ = redact(item)
    if len(canonical_json(cleaned)) > MAX_RECORD_BYTES:
        return None, "record_too_large", None
    return str(key), cleaned, sha256_json({"key": str(key), "record": cleaned})


def pull(conn, workspace_id, instance_id, *, vault, policy, max_items=10_000, max_pages=200, time_budget_s=60.0):
    """L1 Observe: read the declared observe endpoint across pages and store each normalized record as durable evidence with its
    exchange provenance. Page by page, records, counters and the resume checkpoint commit together, so an interrupted pull keeps
    what it read and the next pull continues from the checkpoint. Nothing is written to the endpoint."""
    row = _instance(conn, workspace_id, instance_id)
    manifest = json.loads(_entry(conn, workspace_id, row["entry_id"])["manifest_json"])
    spec = manifest.get("observe")
    if not spec:
        raise ConnectorError("no_observe_endpoint", "The manifest declares no observe endpoint", 409)
    mapping = spec.get("record") or {"key": "$.id"}
    client, secret = _client(row, manifest, vault, policy)
    running = conn.execute("SELECT started_at FROM connector_exchanges WHERE workspace_id=? AND connector_id=? AND status='running' "
                           "ORDER BY started_at DESC LIMIT 1", (workspace_id, instance_id)).fetchone()
    if running is not None and time.time() - _epoch(running["started_at"]) < 120:
        raise ConnectorError("pull_in_progress", "A pull for this connector is already running", 409)
    checkpoint = json.loads(row["pull_checkpoint"]) if row["pull_checkpoint"] else None
    pagination = manifest.get("pagination") or {"style": "none"}
    style = pagination["style"]
    kwargs = {k: v for k, v in pagination.items() if k in ("cursor_param", "cursor_field", "items_field", "offset_param", "limit_param", "page_size", "page_param")}
    exchange_id, started = new_id("xch"), now_iso()
    with tx(conn):
        conn.execute("UPDATE connector_exchanges SET status='abandoned' WHERE workspace_id=? AND connector_id=? AND status='running'", (workspace_id, instance_id))
        conn.execute("INSERT INTO connector_exchanges(id,workspace_id,connector_id,kind,status,started_at,config_revision,fingerprint,manifest_digest,"
                     "start_query,resumed) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (exchange_id, workspace_id, instance_id, "observe", "running", started, row["config_revision"], fingerprint(row),
                      row["manifest_digest"], json.dumps(checkpoint["query"]) if checkpoint else None, 1 if checkpoint else 0))
    counters = {"seen": 0, "new": 0, "changed": 0, "duplicate": 0, "rejected": 0}
    reasons = {}
    deadline = time.monotonic() + time_budget_s

    def fetch(query):
        response = client.request(spec.get("method", "GET"), spec["path"], query)
        if response.status in (401, 403):
            raise ConnectorError("credential_rejected", "The endpoint rejected the credential", 502)
        if response.status != 200:
            raise ConnectorError("unexpected_status", f"The observe request returned {response.status}", 502)
        return response.json()

    last_next, status, error = None, "complete", None
    try:
        for items, nxt in kit.paginate_pages(fetch, style, start=checkpoint["query"] if checkpoint else None, max_pages=max_pages, **kwargs):
            observed_at = now_iso()
            with tx(conn):
                for item in items:
                    key, cleaned, digest = normalize_record(item, mapping)
                    counters["seen"] += 1
                    if key is None:
                        counters["rejected"] += 1
                        reasons[cleaned] = reasons.get(cleaned, 0) + 1
                        continue
                    known = conn.execute("SELECT 1 FROM connector_observations WHERE workspace_id=? AND connector_id=? AND record_key=? LIMIT 1",
                                         (workspace_id, instance_id, key)).fetchone()
                    inserted = conn.execute("INSERT INTO connector_observations(workspace_id,connector_id,record_key,record_hash,record_json,exchange_id,observed_at) "
                                            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(workspace_id,connector_id,record_key,record_hash) DO NOTHING",
                                            (workspace_id, instance_id, key, digest, canonical_json(cleaned), exchange_id, observed_at)).rowcount
                    counters["duplicate" if not inserted else "changed" if known else "new"] += 1
                conn.execute("UPDATE connector_exchanges SET requests=?, records_seen=?, new_records=?, changed_records=?, duplicate_records=?, rejected_records=? "
                             "WHERE id=?", (client.requests, counters["seen"], counters["new"], counters["changed"], counters["duplicate"], counters["rejected"], exchange_id))
                conn.execute("UPDATE connector_instances SET pull_checkpoint=? WHERE id=?",
                             (json.dumps({"query": nxt, "exchange_id": exchange_id}) if nxt else None, instance_id))
            last_next = nxt
            if counters["seen"] >= max_items and nxt:
                status = "partial"
                break
            if nxt and time.monotonic() > deadline:
                status, error = "partial", "time_budget_exceeded"
                break
        else:
            if last_next:
                status = "partial"
        if last_next and status == "complete":
            status = "partial"
    except (kit.EgressDenied, kit.ConnectionFailure, ConnectorError, ValueError) as exc:
        status = "failed"
        error = getattr(exc, "code", None) or getattr(exc, "kind", None) or ("unreadable_response" if isinstance(exc, ValueError) else "error")
        failure = exc
    finished = now_iso()
    with tx(conn):
        conn.execute("UPDATE connector_exchanges SET status=?, finished_at=?, error_code=?, requests=? WHERE id=?",
                     (status, finished, error, client.requests, exchange_id))
        if status in ("complete", "partial"):
            conn.execute("UPDATE connector_instances SET exchange_count=exchange_count+?, observe_exchanges=observe_exchanges+1, "
                         "records_observed=records_observed+?, first_exchange_at=COALESCE(first_exchange_at,?), "
                         "authenticated_at=CASE WHEN ?=1 THEN ? ELSE authenticated_at END WHERE id=?",
                         (client.requests, counters["new"] + counters["changed"], finished, 1 if _needs_credential(manifest) else 0, finished, instance_id))
    if status == "failed":
        code = error or "error"
        raise ConnectorError(code, kit.redact(str(failure), secret) if code not in ("credential_rejected", "unexpected_status") else str(failure), 502)
    out = view(_instance(conn, workspace_id, instance_id), manifest, conn)
    out["pulled"] = counters["seen"]
    out["pull"] = {"exchange_id": exchange_id, "status": status, "complete": status == "complete", "resumed": checkpoint is not None,
                   "new_records": counters["new"], "changed_records": counters["changed"], "duplicate_records": counters["duplicate"],
                   "rejected_records": counters["rejected"], "rejected_reasons": reasons, "requests": client.requests, "error": error}
    return out


def list_observations(conn, workspace_id, instance_id, *, after=0, limit=100):
    """Stored external records in storage order. Each page recomputes every record hash, so tampering shows as ``integrity: false``."""
    _instance(conn, workspace_id, instance_id)
    rows = conn.execute("SELECT * FROM connector_observations WHERE workspace_id=? AND connector_id=? AND seq>? ORDER BY seq LIMIT ?",
                        (workspace_id, instance_id, after, limit + 1)).fetchall()
    more = len(rows) > limit
    items, intact = [], True
    for r in rows[:limit]:
        record = json.loads(r["record_json"])
        ok = sha256_json({"key": r["record_key"], "record": record}) == r["record_hash"]
        intact = intact and ok
        items.append({"seq": r["seq"], "key": r["record_key"], "hash": r["record_hash"], "record": record, "exchange_id": r["exchange_id"],
                      "observed_at": r["observed_at"], "integrity": ok})
    return {"items": items, "next_after": items[-1]["seq"] if more and items else None, "integrity_verified": intact,
            "evidence_class": "connector_observation", "business_outcome": "unverified"}


def list_exchanges(conn, workspace_id, instance_id, limit=50):
    _instance(conn, workspace_id, instance_id)
    return [{"id": r["id"], "kind": r["kind"], "status": r["status"], "started_at": r["started_at"], "finished_at": r["finished_at"],
             "config_revision": r["config_revision"], "fingerprint": r["fingerprint"], "manifest_digest": r["manifest_digest"],
             "requests": r["requests"], "records_seen": r["records_seen"], "new_records": r["new_records"], "changed_records": r["changed_records"],
             "duplicate_records": r["duplicate_records"], "rejected_records": r["rejected_records"], "resumed": bool(r["resumed"]),
             "error_code": r["error_code"]}
            for r in conn.execute("SELECT * FROM connector_exchanges WHERE workspace_id=? AND connector_id=? ORDER BY started_at DESC, id LIMIT ?",
                                  (workspace_id, instance_id, limit)).fetchall()]


def verify_probe(conn, workspace_id, instance_id, *, vault, policy):
    """L3 probe: bind the read-only contract to the provider's own statement of whose credential this is, and record what the
    verification applies to (the fingerprint) and the account and environment the provider reported."""
    row = _instance(conn, workspace_id, instance_id)
    manifest = json.loads(_entry(conn, workspace_id, row["entry_id"])["manifest_json"])
    if "verification" not in manifest:
        raise ConnectorError("l3_not_declared", "The manifest does not declare a verification contract", 409)
    client, secret = _client(row, manifest, vault, policy)
    provider = ReadOnlyHttpProvider(row["name"], manifest["verification"], client, expected_account=row["expected_account"],
                                    expected_environment=row["expected_environment"])
    authority = provider.authority()
    result = {"authority": authority, "read_only": True, "objects": sorted(manifest["verification"]["objects"]), "checked_at": now_iso(),
              "fingerprint": fingerprint(row), "config_revision": row["config_revision"]}
    ok = authority["state"] == "verified"
    stamp = now_iso()
    with tx(conn):
        conn.execute("UPDATE connector_instances SET verified_level=?, verified_at=?, verification_json=?, bound_fingerprint=?, bound_account=?, "
                     "bound_environment=?, authenticated_at=CASE WHEN ?=1 THEN ? ELSE authenticated_at END WHERE id=?",
                     ("L3" if ok else None, stamp if ok else None, json.dumps(result), fingerprint(row) if ok else None,
                      authority.get("account") if ok else None, authority.get("environment") if ok else None,
                      1 if ok and _needs_credential(manifest) else 0, stamp, instance_id))
    return view(_instance(conn, workspace_id, instance_id), manifest, conn)


def grant(conn, workspace_id, instance_id, level):
    """Raise the authority granted to an instance. Each level needs its own evidence; none follows from observation, and a grant
    is only as current as the configuration it was verified for."""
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
    if level == "L2" and row["observe_exchanges"] < 1:
        raise ConnectorError("evidence_required", "L2 needs at least one completed data exchange (a pull or a webhook delivery); a health check is not one", 409)
    if level == "L3":
        problems = authority_problems(conn, row, manifest)
        if problems:
            raise ConnectorError("evidence_required", "L3 needs a current passed verification probe (POST /v1/connectors/{id}/verify): " + ", ".join(problems), 409)
    if level not in granted:
        granted.append(level)
        with tx(conn):
            conn.execute("UPDATE connector_instances SET granted_levels=? WHERE id=?", (json.dumps(granted), instance_id))
    return view(_instance(conn, workspace_id, instance_id), manifest, conn)


def verifier_providers(conn, workspace_id, *, vault, policy, taken=()):
    """Read-only providers this workspace's connectors contribute. An instance appears only while its authority is current: granted
    L3, verification bound to the present manifest, endpoint, credential and expectations, credential not expired. The provider then
    re-asks the endpoint whose account it is and refuses if it differs from the account that was verified."""
    found = {}
    rows = conn.execute("SELECT * FROM connector_instances WHERE workspace_id=? AND verified_level='L3'", (workspace_id,)).fetchall()
    for row in rows:
        if "L3" not in json.loads(row["granted_levels"]) or row["name"] in taken or row["name"] in found:
            continue
        entry = conn.execute("SELECT manifest_json FROM connector_catalog WHERE workspace_id=? AND entry_id=?", (workspace_id, row["entry_id"])).fetchone()
        if entry is None:
            continue
        manifest = json.loads(entry["manifest_json"])
        if "verification" not in manifest or authority_problems(conn, row, manifest):
            continue
        try:
            client, _ = _client(row, manifest, vault, policy)
        except ConnectorError:
            continue
        found[row["name"]] = ReadOnlyHttpProvider(row["name"], manifest["verification"], client, expected_account=row["bound_account"],
                                                  expected_environment=row["bound_environment"])
    return found


def list_instances(conn, workspace_id):
    out = []
    for row in conn.execute("SELECT * FROM connector_instances WHERE workspace_id=? ORDER BY name", (workspace_id,)).fetchall():
        entry = conn.execute("SELECT manifest_json FROM connector_catalog WHERE workspace_id=? AND entry_id=?", (workspace_id, row["entry_id"])).fetchone()
        out.append(view(row, json.loads(entry["manifest_json"]) if entry else None, conn))
    return out


def get_instance(conn, workspace_id, instance_id):
    row = _instance(conn, workspace_id, instance_id)
    entry = conn.execute("SELECT manifest_json FROM connector_catalog WHERE workspace_id=? AND entry_id=?", (workspace_id, row["entry_id"])).fetchone()
    return view(row, json.loads(entry["manifest_json"]) if entry else None, conn)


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
                     "observe_exchanges=observe_exchanges+1, records_observed=records_observed+?, first_exchange_at=COALESCE(first_exchange_at,?) WHERE id=?",
                     (stamp, len(events), stamp, instance_id))
    return result
