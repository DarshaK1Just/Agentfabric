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
    account = "acct_alpha"
    fail_cursor = None  # a /v1/orders request starting at this cursor always answers 503
    cursors = []
    requests = []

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
        Service.requests.append(url.path)
        if url.path == "/big":
            data = b"[" + b"0," * (5 * 1024 * 1024) + b"0]"
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:  # the client stops reading at its size limit; that is the behaviour under test
                pass
            return
        if url.path == "/health":
            return self._send(200, {"ok": True})
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self._send(401, {"error": "bad token"})
        query = parse_qs(url.query)
        if url.path == "/v1/account":
            return self._send(200, {"account": {"id": Service.account}, "mode": "test"})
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
            Service.cursors.append(start)
            if Service.fail_cursor is not None and start == Service.fail_cursor:
                return self._send(503, {"error": "unavailable"})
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
            "retry": {"max_attempts": 3, "backoff_s": 0, "retry_on": [429]},
            "pagination": {"style": "cursor", "cursor_param": "cursor", "cursor_field": "next_cursor", "limit_param": "limit", "page_size": 100},
            "observe": {"path": "/v1/orders", "method": "GET", "record": {"key": "$.id"}},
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
        Service.account, Service.fail_cursor = "acct_alpha", None
        Service.cursors.clear()
        Service.requests.clear()
        ORDERS[:] = [{"id": f"ord_{i:04d}", "status": "paid" if i % 3 else "refunded"} for i in range(1, 251)]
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
        self.assertEqual((cx["status"], cx["authenticated"], cx["executed"], cx["health"]["code"]), ("connected", False, False, "healthy"),
                         "a passing health check is not an end-to-end integration")
        self.assertEqual(cx["verified_level"], None)
        counts = self.get("/v1/connectors/counts").json()
        self.assertEqual((counts["connected"], counts["authenticated"], counts["executed"], counts["verified"]), (1, 0, 0, 0),
                         "a public health endpoint proves reachability, not that the credential was accepted or that data flows")
        cx = self.post(f"/v1/connectors/{cx['id']}/pull", key=self.admin).json()
        self.assertTrue(cx["authenticated"] and cx["executed"])
        counts = self.get("/v1/connectors/counts").json()
        self.assertEqual((counts["authenticated"], counts["executed"]), (1, 1))

    def test_observe_pulls_every_page_through_retry_and_stays_l1(self):
        self.imported()
        cx = self.create()
        out = self.post(f"/v1/connectors/{cx['id']}/pull", key=self.admin).json()
        self.assertEqual(out["pulled"], 250)
        self.assertEqual(out["granted_levels"], ["L1"], "observation confers no authority")
        self.assertEqual(Service.writes, [], "no write was ever sent")
        self.assertGreaterEqual(out["exchange_count"], 4, "three pages plus the retried throttle")
        self.assertEqual((out["pull"]["new_records"], out["pull"]["status"]), (250, "complete"))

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
        self.assertEqual(grant("L2").status_code, 409, "a health check is not a data exchange")
        self.post(f"/v1/connectors/{cid}/pull", key=self.admin)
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
        self.post(f"/v1/connectors/{cid}/pull", key=self.admin)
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


class EgressTests(unittest.TestCase):
    def test_a_name_that_changes_between_the_check_and_the_connection_is_judged_at_connect_time(self):
        server = Servers()
        self.addCleanup(server.close)
        port = server.server.server_address[1]
        answers = iter([["93.184.216.34"], ["127.0.0.1"], ["127.0.0.1"]])  # public for the preflight, loopback afterwards (rebinding)
        policy = kit.EgressPolicy(resolver=lambda host: next(answers), allow_http=True)
        client = kit.HttpClient(f"http://rebind.example:{port}", policy=policy, retry=kit.RetryPolicy(max_attempts=1))
        with self.assertRaises(kit.EgressDenied) as caught:
            client.request("GET", "/health")
        self.assertEqual(caught.exception.code, "private_address_refused")
        self.assertEqual(Service.requests, [], "no connection reached the loopback service")

    def test_an_oversized_response_is_an_error_not_a_silently_truncated_success(self):
        server = Servers()
        self.addCleanup(server.close)
        client = kit.HttpClient(server.url, policy=kit.EgressPolicy(allow_private=True), retry=kit.RetryPolicy(max_attempts=1))
        with self.assertRaises(kit.EgressDenied) as caught:
            client.request("GET", "/big")
        self.assertEqual(caught.exception.code, "response_too_large")

    def test_manifest_bounds_reject_unbounded_limits(self):
        for over in ({"limits": {"rate_per_s": 100000}}, {"limits": {"rate_per_s": 5, "burst": 5000}},
                     {"pagination": {"style": "cursor", "page_size": 100000}}):
            self.assertTrue({"invalid_limits", "invalid_pagination"} & {p["code"] for p in validate(manifest(**over))}, over)


@secrets_required
@studio_required
class ConnectorLifecycleTests(StudioCase):
    connector_allow_private = True
    secret_keys = "k1:" + (generate_key() if has_module("cryptography") else "")

    def setUp(self):
        super().setUp()
        self.svc = Servers()
        self.addCleanup(self.svc.close)
        _, self.admin = create_key(self.conn, self.workspace, "operator", "secrets-admin", permissions=["secrets"])
        self.post("/v1/connectors/catalog/import", {"entries": [manifest()]}, key=self.admin)
        r = self.post("/v1/connectors", {"entry_id": "acme.orders", "name": "orders", "base_url": self.svc.url, "credential": TOKEN,
                                         "expected_account": "acct_alpha", "expected_environment": "test"}, key=self.admin)
        self.assertEqual(r.status_code, 201, r.text)
        self.cid = r.json()["id"]

    def call(self, step, body=None):
        return self.post(f"/v1/connectors/{self.cid}/{step}", body, key=self.admin)

    def granted_l3(self):
        self.call("pull")
        self.assertEqual(self.call("grant", {"level": "L2"}).status_code, 200)
        self.assertEqual(self.call("verify").json()["verified_level"], "L3")
        out = self.call("grant", {"level": "L3"})
        self.assertEqual(out.json()["authority"], {"valid_as_verifier": True, "problems": []})
        return out.json()

    def providers(self):
        return {i["name"]: i for i in self.get("/v1/providers").json()["items"]}

    def test_every_change_to_what_was_verified_invalidates_verification_and_grants(self):
        before = self.granted_l3()
        self.assertEqual(self.providers()["orders"]["state"], "ready")
        for body, reason in (({"expected_account": "acct_other"}, "expected_account_changed"), ({"expected_environment": "live"}, "expected_environment_changed"),
                             ({"credential": TOKEN}, "credential_rotated")):
            if self.get(f"/v1/connectors/{self.cid}").json()["granted_levels"] == ["L1"]:
                self.granted_l3()
            revision = self.get(f"/v1/connectors/{self.cid}").json()["config_revision"]
            r = self.client.patch(f"/v1/connectors/{self.cid}", json=body, headers={"Authorization": f"Bearer {self.admin}"})
            self.assertEqual(r.status_code, 200, r.text)
            after = r.json()
            self.assertEqual((after["granted_levels"], after["verified_level"], after["authenticated"], after["executed"], after["status"]),
                             (["L1"], None, False, False, "configured"), reason)
            self.assertEqual(after["config_revision"], revision + 1)
            self.assertNotIn("orders", self.providers(), "the provider disappears until re-verified")
            # restore the expectations that match the server, then verify again: authority returns only through the probe
            self.client.patch(f"/v1/connectors/{self.cid}", json={"expected_account": "acct_alpha", "expected_environment": "test"},
                              headers={"Authorization": f"Bearer {self.admin}"})
        log = self.get(f"/v1/connectors/{self.cid}/invalidations").json()["items"]
        self.assertTrue({"expected_account_changed", "expected_environment_changed", "credential_rotated"} <= {i["reason"] for i in log})
        self.assertEqual(log[0]["previous_granted"], ["L1", "L2", "L3"])
        self.granted_l3()
        self.assertEqual(self.providers()["orders"]["state"], "ready")

    def test_changing_the_endpoint_invalidates_and_an_unchanged_patch_does_nothing(self):
        self.granted_l3()
        same = self.client.patch(f"/v1/connectors/{self.cid}", json={"base_url": self.svc.url, "expected_account": "acct_alpha"},
                                 headers={"Authorization": f"Bearer {self.admin}"}).json()
        self.assertEqual(same["granted_levels"], ["L1", "L2", "L3"])
        other = Servers()
        self.addCleanup(other.close)
        moved = self.client.patch(f"/v1/connectors/{self.cid}", json={"base_url": other.url}, headers={"Authorization": f"Bearer {self.admin}"}).json()
        self.assertEqual((moved["granted_levels"], moved["verified_level"], moved["base_url"]), (["L1"], None, other.url))
        refused = self.client.patch(f"/v1/connectors/{self.cid}", json={"base_url": "http://10.0.0.5/"}, headers={"Authorization": f"Bearer {self.admin}"})
        self.assertIn(refused.status_code, (200, 422))

    def test_reimporting_a_different_manifest_invalidates_instances_of_that_entry(self):
        self.granted_l3()
        same = self.post("/v1/connectors/catalog/import", {"entries": [manifest()]}, key=self.admin)
        self.assertEqual(self.get(f"/v1/connectors/{self.cid}").json()["granted_levels"], ["L1", "L2", "L3"], "same digest: nothing changes")
        changed = manifest(version="1.0.1")
        self.assertEqual(self.post("/v1/connectors/catalog/import", {"entries": [changed]}, key=self.admin).status_code, 200)
        cx = self.get(f"/v1/connectors/{self.cid}").json()
        self.assertEqual((cx["granted_levels"], cx["verified_level"]), (["L1"], None))
        self.assertNotIn("orders", self.providers())
        self.assertIn("manifest_changed", [i["reason"] for i in self.get(f"/v1/connectors/{self.cid}/invalidations").json()["items"]])

    def test_an_expired_credential_is_never_sent_and_removes_verifier_authority(self):
        self.granted_l3()
        self.conn.execute("UPDATE connector_instances SET credential_set_at='2020-01-01T00:00:00Z' WHERE id=?", (self.cid,))
        self.conn.commit()
        Service.requests.clear()
        checked = self.call("check").json()
        self.assertEqual((checked["status"], checked["health"]["code"]), ("failing", "credential_expired"))
        self.assertEqual(Service.requests, [], "an expired credential is not sent to the endpoint")
        for step in ("pull", "verify"):
            r = self.call(step)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "credential_expired"), step)
        self.assertNotIn("orders", self.providers())
        self.assertIn("credential_expired", self.get(f"/v1/connectors/{self.cid}").json()["authority"]["problems"])

    def test_the_provider_stops_acting_when_the_endpoint_reports_a_different_account(self):
        self.granted_l3()
        self.assertEqual(self.providers()["orders"]["state"], "ready")
        Service.account = "acct_other"  # the same credential now belongs to a different account
        blocked = self.providers()["orders"]
        self.assertEqual((blocked["state"], blocked["reason"]), ("blocked", "account_differs_from_expectation"))

    def test_l4_and_l5_stay_blocked_even_for_a_fully_verified_connector(self):
        self.granted_l3()
        for level in ("L4", "L5"):
            self.assertEqual(self.call("grant", {"level": level}).status_code, 409)

    def test_an_oversized_endpoint_response_fails_the_pull_with_a_clear_code(self):
        other = manifest(id="acme.big", observe={"path": "/big", "method": "GET", "record": {"key": "$.id"}}, pagination={"style": "none"})
        self.post("/v1/connectors/catalog/import", {"entries": [other]}, key=self.admin)
        cx = self.post("/v1/connectors", {"entry_id": "acme.big", "name": "big", "base_url": self.svc.url, "credential": TOKEN}, key=self.admin).json()
        r = self.post(f"/v1/connectors/{cx['id']}/pull", key=self.admin)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (502, "response_too_large"))


@secrets_required
@studio_required
class ConnectorEvidenceTests(ConnectorLifecycleTests):
    def observations(self, after=0, limit=500):
        return self.get(f"/v1/connectors/{self.cid}/observations?after={after}&limit={limit}").json()

    def test_a_pull_stores_normalized_records_with_provenance_and_repeats_deduplicate(self):
        out = self.call("pull").json()["pull"]
        self.assertEqual((out["status"], out["new_records"], out["duplicate_records"], out["complete"]), ("complete", 250, 0, True))
        stored = self.observations()
        self.assertEqual((len(stored["items"]), stored["integrity_verified"], stored["evidence_class"], stored["business_outcome"]),
                         (250, True, "connector_observation", "unverified"))
        first = stored["items"][0]
        self.assertEqual((first["key"], first["record"]["status"], first["exchange_id"] == out["exchange_id"]), ("ord_0001", "paid", True))
        again = self.call("pull").json()["pull"]
        self.assertEqual((again["new_records"], again["duplicate_records"], again["changed_records"]), (0, 250, 0))
        self.assertEqual(len(self.observations()["items"]), 250, "identical records are stored once")
        exchanges = self.get(f"/v1/connectors/{self.cid}/exchanges").json()["items"]
        self.assertEqual([e["status"] for e in exchanges], ["complete", "complete"])
        self.assertEqual(exchanges[0]["fingerprint"], exchanges[1]["fingerprint"])

    def test_a_changed_record_is_a_new_version_and_history_is_kept(self):
        self.call("pull")
        ORDERS[0] = {"id": "ord_0001", "status": "refunded"}
        out = self.call("pull").json()["pull"]
        self.assertEqual((out["changed_records"], out["new_records"], out["duplicate_records"]), (1, 0, 249))
        versions = [i["record"]["status"] for i in self.observations()["items"] if i["key"] == "ord_0001"]
        self.assertEqual(versions, ["paid", "refunded"])

    def test_an_interrupted_pull_keeps_what_it_read_and_the_next_pull_resumes_from_the_checkpoint(self):
        Service.fail_cursor = 200  # third page fails
        failed = self.call("pull")
        self.assertEqual((failed.status_code, failed.json()["error"]["code"]), (502, "unexpected_status"))
        self.assertEqual(len(self.observations()["items"]), 200, "the two pages read before the failure are durable")
        cx = self.get(f"/v1/connectors/{self.cid}").json()
        self.assertTrue(cx["pull_resumable"])
        self.assertEqual(self.get(f"/v1/connectors/{self.cid}/exchanges").json()["items"][0]["status"], "failed")
        Service.fail_cursor = None
        Service.cursors.clear()
        resumed = self.call("pull").json()["pull"]
        self.assertEqual((resumed["status"], resumed["resumed"], resumed["new_records"]), ("complete", True, 50))
        self.assertEqual(Service.cursors, [200], "resumed from the saved cursor, not from the start")
        self.assertEqual(len(self.observations()["items"]), 250)
        self.assertFalse(self.get(f"/v1/connectors/{self.cid}").json()["pull_resumable"])

    def test_records_without_a_usable_key_are_rejected_and_counted_and_tampering_is_detected(self):
        ORDERS[1] = {"status": "no id"}
        ORDERS[2] = {"id": "bad key with spaces", "status": "x"}
        out = self.call("pull").json()["pull"]
        self.assertEqual((out["new_records"], out["rejected_records"], out["rejected_reasons"]), (248, 2, {"invalid_key": 2}))
        self.conn.execute("UPDATE connector_observations SET record_json='{\"id\":\"ord_0004\",\"status\":\"forged\"}' WHERE record_key='ord_0004'")
        self.conn.commit()
        stored = self.observations()
        self.assertFalse(stored["integrity_verified"])
        self.assertFalse(next(i for i in stored["items"] if i["key"] == "ord_0004")["integrity"])

    def test_pages_of_observations_are_walkable_and_tenant_scoped(self):
        self.call("pull")
        first = self.observations(limit=100)
        second = self.observations(after=first["next_after"], limit=100)
        keys = [i["key"] for i in first["items"]] + [i["key"] for i in second["items"]]
        self.assertEqual((len(keys), len(set(keys))), (200, 200))
        _, _, other_viewer = self.make_workspace("other-tenant")
        self.assertEqual(self.get(f"/v1/connectors/{self.cid}/observations", key=other_viewer).status_code, 404)

    def test_a_credential_rotation_invalidates_the_instance_but_keeps_stored_evidence(self):
        self.call("pull")
        self.client.patch(f"/v1/connectors/{self.cid}", json={"credential": TOKEN}, headers={"Authorization": f"Bearer {self.admin}"})
        self.assertEqual(len(self.observations()["items"]), 250)
        self.assertFalse(self.get(f"/v1/connectors/{self.cid}").json()["executed"], "the new configuration has not exchanged data yet")
