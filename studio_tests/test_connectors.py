"""Connector catalog, instances and the capability ladder, against real local HTTP services (no mocked transport)."""
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .helpers import StudioCase, has_module, secrets_required, studio_required

if has_module("fastapi"):
    from agentfabric.connectors import validate
    from agentfabric.connectors import kit
    from agentfabric.connectors.importers import from_mcp_tools, from_openapi, validate_catalog
    from agentfabric.studio.auth import create_key
    from agentfabric.studio.vault import generate_key

TOKEN = "svc-token-abcdef123456"
ORDERS = [{"id": f"ord_{i:04d}", "status": "paid" if i % 3 else "refunded"} for i in range(1, 251)]


class Service(BaseHTTPRequestHandler):
    """A small authenticated business API: bearer auth, cursor pagination, account identity, object read-back, 429 once."""
    throttled = {"done": False}
    writes = []

    def log_message(self, *a):
        pass

    def _send(self, status, body=None):
        data = json.dumps(body if body is not None else {}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/health":
            return self._send(200, {"ok": True})
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self._send(401, {"error": "bad token"})
        query = parse_qs(url.query)
        if url.path == "/v1/account":
            return self._send(200, {"account": {"id": "acct_alpha"}, "mode": "test"})
        if url.path == "/v1/orders":
            if not Service.throttled["done"]:
                Service.throttled["done"] = True
                self.send_response(429)
                self.send_header("Retry-After", "0")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start = int(query.get("cursor", ["0"])[0])
            size = int(query.get("limit", ["100"])[0])
            chunk = ORDERS[start:start + size]
            return self._send(200, {"items": chunk, "next_cursor": str(start + size) if start + size < len(ORDERS) else None})
        if url.path.startswith("/v1/orders/"):
            found = [o for o in ORDERS if o["id"] == url.path.rsplit("/", 1)[1]]
            return self._send(200, found[0]) if found else self._send(404, {})
        self._send(404, {})

    def do_POST(self):
        Service.writes.append(self.path)
        self._send(200, {})


def manifest(**over):
    base = {"schema": "agentfabric.connector/v1", "id": "acme.orders", "name": "Acme Orders", "version": "1.0.0",
            "category": "business_application", "mechanism": "http", "source": {"origin": "custom", "license": "proprietary"},
            "auth": {"scheme": "bearer", "scopes": ["orders:read"], "rotation_days": 90},
            "health": {"method": "GET", "path": "/health", "expect_status": [200]},
            "retry": {"max_attempts": 3, "backoff_s": 0, "retry_on": [429, 503]},
            "pagination": {"style": "cursor", "cursor_param": "cursor", "cursor_field": "next_cursor", "limit_param": "limit", "page_size": 100},
            "observe": {"path": "/v1/orders", "method": "GET"},
            "capabilities": {"L1": {"supported": True}, "L2": {"supported": True}, "L3": {"supported": True}},
            "verification": {"read_only": True, "objects": {"order": {"method": "GET", "path": "/v1/orders/{id}"}},
                             "authority": {"account_path": "/v1/account", "account_field": "account.id", "environment_field": "mode"}}}
    base.update(over)
    return base


class ManifestContractTests(unittest.TestCase):
    def codes(self, doc):
        return {p["code"] for p in validate(doc)}

    def test_a_complete_manifest_is_valid(self):
        self.assertEqual(validate(manifest()), [])

    def test_levels_cannot_be_skipped_and_l3_must_be_read_only_and_bound_to_an_account(self):
        doc = manifest(capabilities={"L1": {"supported": True}, "L3": {"supported": True}})
        self.assertIn("level_gap", self.codes(doc))
        writable = manifest()
        writable["verification"]["read_only"] = False
        self.assertIn("verification_must_be_read_only", self.codes(writable))
        post = manifest()
        post["verification"]["objects"]["order"]["method"] = "POST"
        self.assertIn("invalid_verification_object", self.codes(post))
        unbound = manifest()
        del unbound["verification"]["authority"]
        self.assertIn("authority_required", self.codes(unbound))
        no_verification = manifest()
        del no_verification["verification"]
        self.assertIn("verification_must_be_read_only", self.codes(no_verification))

    def test_l4_and_l5_need_their_own_declared_dependencies(self):
        doc = manifest(capabilities={**manifest()["capabilities"], "L4": {"supported": True}, "L5": {"supported": True}})
        self.assertTrue({"reproduction_required", "governance_required"} <= self.codes(doc))

    def test_webhook_needs_a_signature_scheme_and_unknown_fields_are_rejected(self):
        doc = manifest(webhook={"mapping": {"event_id": "$.id", "execution_id": "$.run", "kind": "$.type"}})
        self.assertIn("webhook_needs_signature", self.codes(doc))
        self.assertIn("unknown_field", self.codes(manifest(surprise=1)))

    def test_openapi_and_mcp_importers_declare_only_what_the_source_proves(self):
        doc = {"info": {"title": "Inventory", "version": "2.0.1"}, "servers": [{"url": "https://inv.example.com"}],
               "components": {"securitySchemes": {"k": {"type": "apiKey", "in": "header", "name": "X-Key"}}},
               "paths": {"/health": {"get": {}}, "/items": {"get": {}, "post": {}}, "/items/{id}": {"get": {}, "delete": {}}}}
        m = from_openapi(doc, license="Apache-2.0")
        self.assertEqual(validate(m), [])
        self.assertEqual((m["auth"]["scheme"], m["capabilities"], m["observe"]["path"]),
                         ("api_key", {"L1": {"supported": True, "notes": "2 read operation(s) documented; 2 write operation(s) not covered"}}, "/health"))
        mcp = from_mcp_tools("files", {"tools": [{"name": "read_file"}, {"name": "list_dir"}]})
        self.assertEqual((validate(mcp), mcp["mechanism"], list(mcp["capabilities"])), ([], "mcp", ["L1"]))

    def test_catalog_scale_validates_thousands_of_generated_entries_quickly_and_reports_failures(self):
        entries = []
        for i in range(1500):  # synthetic catalog rows derived from templates: they prove schema handling, not integrations
            m = manifest(id=f"synthetic.svc-{i:04d}", name=f"Synthetic {i}", mechanism=("http", "openapi", "mcp", "webhook")[i % 4] if i % 4 != 3 else "http",
                         category=("inference", "tool_server", "automation", "retrieval", "ml_batch")[i % 5])
            m["capabilities"] = {"L1": {"supported": True}}
            m.pop("verification")
            entries.append(m)
        entries[10]["version"] = "not-semver"
        entries[11]["id"] = entries[12]["id"]
        started = time.perf_counter()
        report = validate_catalog(entries)
        elapsed = time.perf_counter() - started
        self.assertEqual((report["total"], report["schema_valid"]), (1500, 1498))
        self.assertLess(elapsed, 5.0)


class Servers:
    def __init__(self):
        Service.throttled["done"] = False
        Service.writes.clear()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Service)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@secrets_required
@studio_required
class ConnectorTests(StudioCase):
    connector_allow_private = True
    secret_keys = "k1:" + (generate_key() if has_module("cryptography") else "")

    def setUp(self):
        super().setUp()
        self.svc = Servers()
        self.addCleanup(self.svc.close)
        _, self.admin = create_key(self.conn, self.workspace, "operator", "secrets-admin", permissions=["secrets"])

    def imported(self, doc=None):
        r = self.post("/v1/connectors/catalog/import", {"entries": [doc or manifest()]}, key=self.admin)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def create(self, **over):
        body = {"entry_id": "acme.orders", "name": "orders", "base_url": self.svc.url, "credential": TOKEN,
                "expected_account": "acct_alpha", "expected_environment": "test", **over}
        r = self.post("/v1/connectors", body, key=self.admin)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def test_discoverable_is_not_connected_and_each_count_moves_only_on_its_own_evidence(self):
        out = self.imported()
        self.assertEqual({k: v for k, v in out["counts"].items() if k != "note"},
                         {"discoverable": 1, "schema_valid": 1, "connected": 0, "authenticated": 0, "executed": 0, "verified": 0})
        cx = self.create()
        self.assertEqual((cx["status"], cx["executed"], cx["authenticated"]), ("configured", False, False))
        cx = self.post(f"/v1/connectors/{cx['id']}/check", key=self.admin).json()
        self.assertEqual((cx["status"], cx["authenticated"], cx["executed"], cx["health"]["code"]), ("connected", False, True, "healthy"))
        self.assertEqual(cx["verified_level"], None)
        counts = self.get("/v1/connectors/counts").json()
        self.assertEqual((counts["connected"], counts["authenticated"], counts["executed"], counts["verified"]), (1, 0, 1, 0),
                         "a public health endpoint proves reachability, not that the credential was accepted")
        cx = self.post(f"/v1/connectors/{cx['id']}/pull", key=self.admin).json()
        self.assertTrue(cx["authenticated"])
        self.assertEqual(self.get("/v1/connectors/counts").json()["authenticated"], 1)

    def test_observe_pulls_every_page_through_retry_and_stays_l1(self):
        self.imported()
        cx = self.create()
        out = self.post(f"/v1/connectors/{cx['id']}/pull", key=self.admin).json()
        self.assertEqual(out["pulled"], 250)
        self.assertEqual(out["granted_levels"], ["L1"], "observation confers no authority")
        self.assertEqual(Service.writes, [], "no write was ever sent")
        self.assertGreaterEqual(out["exchange_count"], 4, "three pages plus the retried throttle")

    def test_wrong_credential_is_diagnosed_as_auth_and_the_secret_is_never_returned(self):
        self.imported()
        cx = self.create(credential="not-the-token")
        out = self.post(f"/v1/connectors/{cx['id']}/pull", key=self.admin)
        self.assertEqual((out.status_code, out.json()["error"]["code"] if "error" in out.json() else out.json().get("code")), (502, "credential_rejected"))
        blob = json.dumps(self.get(f"/v1/connectors/{cx['id']}").json()) + json.dumps(self.get("/v1/connectors").json())
        self.assertNotIn("not-the-token", blob)
        self.assertNotIn(TOKEN, blob)

    def test_unreachable_endpoint_is_a_network_diagnosis(self):
        self.imported()
        cx = self.create(base_url="http://127.0.0.1:9")
        out = self.post(f"/v1/connectors/{cx['id']}/check", key=self.admin).json()
        self.assertEqual((out["status"], out["health"]["stage"], out["health"]["code"]), ("failing", "network", "unreachable"))

    def test_capability_ladder_requires_evidence_for_each_level(self):
        self.imported()
        cx = self.create()
        cid = cx["id"]
        grant = lambda level: self.post(f"/v1/connectors/{cid}/grant", {"level": level}, key=self.admin)
        self.assertEqual(grant("L2").status_code, 409, "L2 needs a real exchange")
        self.post(f"/v1/connectors/{cid}/check", key=self.admin)
        self.assertEqual(grant("L2").json()["granted_levels"], ["L1", "L2"])
        self.assertEqual(grant("L3").status_code, 409, "L3 needs a passed verification probe")
        self.assertEqual(grant("L5").status_code, 409)
        verified = self.post(f"/v1/connectors/{cid}/verify", key=self.admin).json()
        self.assertEqual((verified["verified_level"], verified["verification"]["authority"]["account"]), ("L3", "acct_alpha"))
        self.assertEqual(grant("L3").json()["granted_levels"], ["L1", "L2", "L3"])
        self.assertEqual(grant("L4").status_code, 409, "not declared by this manifest")
        self.assertEqual(self.get("/v1/connectors/counts").json()["verified"], 1)

    def test_authority_mismatch_blocks_verification(self):
        self.imported()
        for field, value in (("expected_account", "acct_someone_else"), ("expected_environment", "live")):
            cx = self.create(name=f"orders-{field[9:12]}", **{field: value})
            out = self.post(f"/v1/connectors/{cx['id']}/verify", key=self.admin).json()
            self.assertEqual((out["verified_level"], out["verification"]["authority"]["state"]), (None, "mismatch"))
            self.assertEqual(self.post(f"/v1/connectors/{cx['id']}/grant", {"level": "L3"}, key=self.admin).status_code, 409)

    def test_verified_connector_becomes_a_read_only_provider_for_this_workspace_only(self):
        self.imported()
        cx = self.create(name="orderbook")
        cid = cx["id"]
        self.post(f"/v1/connectors/{cid}/check", key=self.admin)
        self.post(f"/v1/connectors/{cid}/grant", {"level": "L2"}, key=self.admin)
        names = lambda key=None: {i["name"] for i in self.get("/v1/providers", key=key).json()["items"]}
        self.assertNotIn("orderbook", names(), "not a provider until verified and granted")
        self.post(f"/v1/connectors/{cid}/verify", key=self.admin)
        self.assertNotIn("orderbook", names(), "verification alone is not a grant")
        self.post(f"/v1/connectors/{cid}/grant", {"level": "L3"}, key=self.admin)
        listed = {i["name"]: i for i in self.get("/v1/providers").json()["items"]}
        self.assertEqual((listed["orderbook"]["state"], listed["orderbook"]["mode"]), ("ready", "read_only"))
        _, _, other_viewer = self.make_workspace("other-tenant")
        self.assertNotIn("orderbook", names(other_viewer), "another tenant never sees this workspace's connector")

    def test_read_only_provider_reads_back_objects_and_refuses_everything_else(self):
        from agentfabric.connectors.verify import ReadOnlyHttpProvider
        spec = manifest()["verification"]
        client = kit.HttpClient(self.svc.url, policy=kit.EgressPolicy(allow_private=True), headers=kit.auth_headers("bearer", TOKEN))
        provider = ReadOnlyHttpProvider("orders", spec, client, expected_account="acct_alpha", expected_environment="test")
        self.assertEqual(provider.get("order", "ord_0001")["data"]["id"], "ord_0001")
        self.assertEqual(provider.get("order", "ord_9999")["status"], "not_found")
        self.assertEqual(provider.get("order", "../etc/passwd")["reason"], "invalid_identifier")
        self.assertEqual(provider.get("customer", "x")["reason"], "unsupported_object")
        with self.assertRaises(kit.EgressDenied):
            client.request("POST", "/v1/orders")
        self.assertEqual(Service.writes, [])
        wrong = ReadOnlyHttpProvider("orders", spec, client, expected_account="acct_beta")
        self.assertEqual(wrong.get("order", "ord_0001")["reason"], "provider_authority_unverified")

    def test_default_policy_refuses_private_hosts_and_credentials_need_the_secrets_permission(self):
        policy = kit.EgressPolicy()
        for url in ("http://127.0.0.1:80/", "https://127.0.0.1/", "https://169.254.169.254/latest", "https://10.0.0.5/", "ftp://example.com/"):
            with self.assertRaises(kit.EgressDenied, msg=url):
                policy.check(url)
        self.assertEqual(kit.EgressPolicy(resolver=lambda h: ["93.184.216.34"]).check("https://example.com/x").hostname, "example.com")
        self.imported()
        r = self.post("/v1/connectors", {"entry_id": "acme.orders", "name": "nocred", "base_url": self.svc.url, "credential": TOKEN})
        self.assertIn(r.status_code, (401, 403), "operator without the secrets permission cannot store a credential")

    def test_invalid_entries_cannot_be_configured_and_tenants_are_isolated(self):
        bad = manifest(id="bad.entry", version="x")
        out = self.imported(bad)
        self.assertEqual((out["results"][0]["status"], out["counts"]["schema_valid"]), ("invalid", 0))
        r = self.post("/v1/connectors", {"entry_id": "bad.entry", "name": "bad", "base_url": self.svc.url}, key=self.admin)
        self.assertEqual(r.status_code, 409)
        self.imported()
        cx = self.create()
        _, other_op, other_viewer = self.make_workspace("someone-else")
        self.assertEqual(self.get(f"/v1/connectors/{cx['id']}", key=other_viewer).status_code, 404)
        self.assertEqual(self.post(f"/v1/connectors/{cx['id']}/check", key=other_op).status_code, 404)
        self.assertEqual(self.get("/v1/connectors/catalog", key=other_viewer).json()["items"], [])


def webhook_manifest():
    return {"schema": "agentfabric.connector/v1", "id": "n8n.automation", "name": "n8n automation", "version": "1.0.0",
            "category": "automation", "mechanism": "webhook", "source": {"origin": "custom", "license": "proprietary"},
            "auth": {"scheme": "hmac_webhook"}, "capabilities": {"L1": {"supported": True}},
            "webhook": {"mapping": {"event_id": "$.event.id", "execution_id": "$.workflow.run_id", "kind": "$.event.type",
                                    "occurred_at": "$.event.at", "agent": "$.workflow.name"}}}


@secrets_required
@studio_required
class WebhookConnectorTests(StudioCase):
    connector_allow_private = True
    secret_keys = "k1:" + (generate_key() if has_module("cryptography") else "")
    SECRET = "whsec_0123456789abcdef"

    def setUp(self):
        super().setUp()
        _, self.admin = create_key(self.conn, self.workspace, "operator", "secrets-admin", permissions=["secrets"])
        self.post("/v1/connectors/catalog/import", {"entries": [webhook_manifest()]}, key=self.admin)
        r = self.post("/v1/connectors", {"entry_id": "n8n.automation", "name": "n8n", "credential": self.SECRET}, key=self.admin)
        self.assertEqual(r.status_code, 201, r.text)
        self.cid = r.json()["id"]

    def send(self, doc, secret=None, signature=None):
        body = json.dumps(doc).encode()
        sig = signature if signature is not None else kit.hmac_signature(secret or self.SECRET, body)
        return self.client.post(f"/v1/connectors/{self.cid}/webhook", content=body,
                                headers={"X-AgentFabric-Signature": sig, "Content-Type": "application/json"})

    def payload(self, event_id="e1", kind="tool_call"):
        return {"workflow": {"run_id": "run-1", "name": "nightly-sync"},
                "event": {"id": event_id, "type": kind, "at": "2026-12-03T10:00:00Z"}, "result": {"rows": 12}}

    def test_signed_payloads_become_events_through_the_ordinary_ingest_path(self):
        r = self.send(self.payload())
        self.assertEqual((r.status_code, r.json()), (200, {"accepted": 1, "duplicates": 0}))
        self.assertEqual(self.send(self.payload()).json(), {"accepted": 0, "duplicates": 1}, "redelivery is idempotent")
        cx = self.get(f"/v1/connectors/{self.cid}").json()
        self.assertEqual((cx["status"], cx["authenticated"], cx["executed"], cx["granted_levels"]), ("connected", True, True, ["L1"]))
        listed = self.get("/v1/external-executions").json()["items"]
        self.assertTrue(any(e["external_id"] == "run-1" and e["agent"] == "nightly-sync" for e in listed), listed)

    def test_bad_signature_wrong_secret_and_tampered_body_are_refused_without_detail(self):
        good = json.dumps(self.payload()).encode()
        for signature in ("", "sha256=deadbeef", kit.hmac_signature("another-secret-value", good)):
            r = self.client.post(f"/v1/connectors/{self.cid}/webhook", content=good, headers={"X-AgentFabric-Signature": signature})
            self.assertEqual(r.status_code, 401)
        tampered = self.client.post(f"/v1/connectors/{self.cid}/webhook", content=good.replace(b"e1", b"e2"),
                                    headers={"X-AgentFabric-Signature": kit.hmac_signature(self.SECRET, good)})
        self.assertEqual(tampered.status_code, 401)
        unknown = self.client.post("/v1/connectors/cnx_does_not_exist/webhook", content=good, headers={"X-AgentFabric-Signature": "x"})
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(self.get("/v1/external-executions").json()["items"], [])

    def test_mapping_failures_are_reported_and_store_nothing(self):
        r = self.send(self.payload(kind="not_a_kind"))
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "mapping_failed"))
        self.assertEqual(self.get("/v1/external-executions").json()["items"], [])
