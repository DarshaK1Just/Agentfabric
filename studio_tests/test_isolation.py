"""M3b: rate limits, quotas and a tenant-isolation sweep over EVERY route of the real API."""
import re
import time
import unittest
import uuid

from .helpers import BASELINE, CANDIDATE, StudioCase, has_module, studio_required
from .test_contracts import refund_contract
from .test_governance import POLICY

if has_module("fastapi"):
    from agentfabric.studio.limits import Limiter, RateLimited, parse_pairs, DEFAULT_RATES, DEFAULT_QUOTAS

PUBLIC = {"/v1/health", "/v1/ready", "/v1/openapi.json"}
ID = re.compile(r"^[a-z]{2,10}_[0-9a-f]{8,}$")


@studio_required
class LimiterUnitTests(unittest.TestCase):
    def test_tokens_refill_with_time_and_exhaustion_reports_a_retry_delay(self):
        now = [0.0]
        limiter = Limiter({"write": 60}, clock=lambda: now[0])  # one per second
        for _ in range(60):
            limiter.take(None, "k", "write")
        with self.assertRaises(RateLimited) as caught:
            limiter.take(None, "k", "write")
        self.assertGreaterEqual(caught.exception.retry_after, 1)
        now[0] += 5
        for _ in range(5):
            limiter.take(None, "k", "write")
        with self.assertRaises(RateLimited):
            limiter.take(None, "k", "write")

    def test_budgets_are_per_key_and_per_class(self):
        limiter = Limiter({"write": 2, "read": 2})
        limiter.take(None, "a", "write"), limiter.take(None, "a", "write")
        with self.assertRaises(RateLimited):
            limiter.take(None, "a", "write")
        limiter.take(None, "b", "write")  # another key is unaffected
        limiter.take(None, "a", "read")  # another class is unaffected

    def test_memory_is_bounded(self):
        limiter = Limiter({"read": 600}, max_buckets=100)
        for n in range(5000):
            limiter.take(None, f"key-{n}", "read")
        self.assertLessEqual(len(limiter._buckets), 100)

    def test_bad_configuration_is_rejected_at_startup(self):
        for text in ("write=0", "nope=5", "read=abc", "read"):
            with self.assertRaises(ValueError):
                parse_pairs(text, DEFAULT_RATES, "rate limit")
        self.assertEqual(parse_pairs("read=5", DEFAULT_RATES, "x")["read"], 5)


class LimitedCase(StudioCase):
    rate_limits = ""
    quotas = ""


@studio_required
class RateLimitTests(LimitedCase):
    rate_limits = "write=5,auth_fail=4"

    def test_a_noisy_key_is_throttled_without_affecting_another_workspace_or_reads(self):
        other, other_op, _ = self.make_workspace("neighbour")
        codes = [self.post("/v1/regression-cases", {"scenario_id": "refund"}).status_code for _ in range(8)]
        self.assertEqual(codes[:5].count(429), 0)
        self.assertIn(429, codes[5:])
        limited = self.post("/v1/regression-cases", {"scenario_id": "refund"})
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.json()["error"]["code"], "rate_limited")
        self.assertGreaterEqual(int(limited.headers["Retry-After"]), 1)
        self.assertEqual(self.get("/v1/jobs").status_code, 200, "reads have their own budget")
        self.assertIn(self.post("/v1/regression-cases", {"scenario_id": "refund"}, key=other_op).status_code, (200, 201),
                      "one tenant's noise must not consume another tenant's budget")

    def test_repeated_bad_keys_are_throttled_before_the_key_is_even_evaluated(self):
        bad = {"Authorization": "Bearer afk_deadbeef.not-the-secret"}
        seen = [self.client.get("/v1/jobs", headers=bad).status_code for _ in range(8)]
        self.assertEqual(seen[:4], [401] * 4)
        self.assertEqual(set(seen[4:]), {429})
        blocked = self.client.get("/v1/jobs", headers={"Authorization": f"Bearer {self.op_key}"})
        # Documented trade-off: the budget is per client address, so a valid key from the same address is throttled too.
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Retry-After", blocked.headers)


@studio_required
class WorkspaceBudgetTests(LimitedCase):
    rate_limits = "workspace=6,read=1000"

    def test_the_workspace_budget_is_shared_by_all_of_its_keys(self):
        from agentfabric.studio.auth import create_key
        _, second = create_key(self.conn, self.workspace, "operator", "second")
        codes = [self.get("/v1/jobs", key=(self.op_key if n % 2 else second)).status_code for n in range(10)]
        self.assertIn(429, codes)
        self.assertEqual(codes[:6].count(429), 0)


@studio_required
class QuotaTests(LimitedCase):
    quotas = "connections=2"

    def test_a_workspace_cannot_exceed_its_resource_quota_and_neighbours_are_unaffected(self):
        other, other_op, _ = self.make_workspace("neighbour")
        ok = [self.post("/v1/connections", {"kind": "python_sdk", "name": f"c{n}"}).status_code for n in range(2)]
        self.assertEqual(ok, [201, 201])
        over = self.post("/v1/connections", {"kind": "python_sdk", "name": "c3"})
        self.assertEqual((over.status_code, over.json()["error"]["code"]), (429, "quota_exceeded"))
        self.assertEqual(self.post("/v1/connections", {"kind": "python_sdk", "name": "n1"}, key=other_op).status_code, 201)
        audited = self.db().execute("SELECT COUNT(*) FROM audit_log WHERE action='quota.exceeded' AND workspace_id=?",
                                    (self.workspace,)).fetchone()[0]
        self.assertEqual(audited, 1)


@studio_required
class StorageQuotaTests(LimitedCase):
    quotas = "bundle_bytes=1"

    def test_new_work_is_refused_once_the_sealed_storage_quota_is_used_but_replays_are_answered(self):
        self.start_worker()
        body = {"scenario_id": "scope", "revision": BASELINE, "role": "baseline"}
        first = self.post("/v1/jobs/scenario-runs", body, idem="storage-quota-key-1")
        self.assertEqual(first.status_code, 202)
        self.wait_job(first.json()["id"], 60)
        refused = self.post("/v1/jobs/scenario-runs", body, idem="storage-quota-key-2")
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (429, "quota_exceeded"))
        replay = self.post("/v1/jobs/scenario-runs", body, idem="storage-quota-key-1")
        self.assertEqual((replay.status_code, replay.json()["replayed"]), (200, True))


@studio_required
class TenantSweepTests(LimitedCase):
    """Seed real resources in workspace A, then probe every route from workspace B with every identifier found."""
    rate_limits = "auth_fail=100000,read=1000000,write=1000000,workspace=1000000"
    lease_seconds = 20.0

    def seed(self):
        self.start_worker()
        for sid in ("refund", "scope"):
            self.run_scenario(sid, BASELINE, "baseline")
            self.run_scenario(sid, CANDIDATE, "candidate")
        self.add_all_cases()
        self.evaluate()
        token = self.post("/v1/connections", {"kind": "python_sdk", "name": "sdk"}).json()["ingest_token"]

        def ev(kind, payload, n):
            return {"execution_id": "sweep-1", "event_id": f"sweep-1:{n}", "kind": kind, "agent": "bot", "revision": "v1",
                    "occurred_at": f"2026-12-01T10:00:0{n}.000Z", "payload": payload}
        events = [ev("execution_started", {}, 1), ev("tool_call", {"tool": "issue_refund", "args": {}}, 2),
                  ev("error", {"type": "RuntimeError", "message": "cannot refund"}, 3), ev("execution_finished", {"status": "failed"}, 4)]
        self.assertEqual(self.post("/v1/ingest/events", {"events": events}, key=token).status_code, 200)
        incident = self.get("/v1/incidents").json()["items"][0]
        harness = self.post("/v1/harnesses", {"name": "h1", "code": "def run(ctx):\n    return 1\n"}).json()
        self.post(f"/v1/incidents/{incident['id']}/repro-cases", {"name": "case1", "harness_id": harness["id"]})
        contract = self.post("/v1/contracts", {"name": "c1", "spec": refund_contract()}).json()
        self.post("/v1/agent-versions", {"agent": "bot", "revision": "r1"})
        self.post("/v1/suites", {"name": "s1", "spec": {"contracts": [contract["id"]], "thresholds": {}}})
        self.post("/v1/action-policies", {"name": "p1", "spec": POLICY})

    def harvest(self, node, found):
        if isinstance(node, dict):
            for value in node.values():
                self.harvest(value, found)
        elif isinstance(node, list):
            for value in node:
                self.harvest(value, found)
        elif isinstance(node, str) and ID.match(node):
            found.add(node)

    def collect_ids(self, routes):
        found = set()
        for path in [p for p in routes if "{" not in p and "ingest" not in p and "otlp" not in p]:
            response = self.get(path)
            if response.status_code == 200:
                self.harvest(response.json(), found)
        return found

    def test_no_route_reveals_or_changes_another_workspaces_resources(self):
        self.seed()
        spec = self.client.get("/v1/openapi.json").json()
        routes = spec["paths"]
        get_paths = [p for p, ops in routes.items() if "get" in ops]
        ids = self.collect_ids(get_paths)
        self.assertGreater(len(ids), 15, "the seed must produce a meaningful set of identifiers")
        other, other_op, _ = self.make_workspace("intruder")

        # sanity: the owner can read through the parameterised routes, so a 404 for the intruder is meaningful
        templated = [p for p in get_paths if "{" in p]
        owner_hits = set()
        for path in templated:
            for ident in ids:
                url = re.sub(r"\{[^}]+\}", ident, path)
                if self.get(url).status_code == 200:
                    owner_hits.add(path)
                    break
        self.assertGreater(len(owner_hits), 12, f"too few parameterised routes were exercised: {sorted(owner_hits)}")

        leaks = []
        for path in templated:
            for ident in ids:
                url = re.sub(r"\{[^}]+\}", ident, path)
                response = self.get(url, key=other_op)
                if response.status_code == 200:
                    leaks.append((url, response.status_code))
                elif response.status_code >= 500:
                    leaks.append((url, f"server error {response.status_code}"))
        self.assertEqual(leaks, [], "cross-tenant reads must not succeed")

        for path in [p for p in get_paths if "{" not in p]:  # list endpoints: the intruder sees nothing of A's
            response = self.get(path, key=other_op)
            if response.status_code == 200:
                seen = set()
                self.harvest(response.json(), seen)
                self.assertEqual(seen & ids, set(), f"{path} leaked identifiers to another workspace")

    def test_every_route_requires_authentication(self):
        routes = self.client.get("/v1/openapi.json").json()["paths"]
        missing = []
        for path, ops in routes.items():
            if path in PUBLIC:
                continue
            for method in ops:
                url = re.sub(r"\{[^}]+\}", "x", path)
                response = self.client.request(method.upper(), url, json={} if method != "get" else None,
                                               headers={"Idempotency-Key": uuid.uuid4().hex})
                if response.status_code not in (401, 404, 411, 413):
                    missing.append((method, path, response.status_code))
        self.assertEqual(missing, [], "an unauthenticated request was not rejected")

    def test_other_workspaces_cannot_mutate_resources_and_state_is_unchanged(self):
        self.seed()
        other, other_op, _ = self.make_workspace("intruder")
        job = self.get("/v1/jobs").json()["items"][0]
        case = self.get("/v1/regression-cases").json()["items"][0]
        run = self.get("/v1/runs").json()["items"][0]
        conn = self.get("/v1/connections").json()["items"][0]
        incident = self.get("/v1/incidents").json()["items"][0]
        attempts = [
            ("POST", f"/v1/jobs/{job['id']}/cancel", {}),
            ("PATCH", f"/v1/regression-cases/{case['id']}", {"in_suite": False}),
            ("DELETE", f"/v1/regression-cases/{case['id']}", None),
            ("POST", f"/v1/runs/{run['id']}/replay-verify", {}),
            ("POST", f"/v1/runs/{run['id']}/reconcile", {"step_id": "x", "outcome": "applied", "evidence": {"source": "s", "reference": "r"}}),
            ("POST", f"/v1/connections/{conn['id']}/verify", {}),
            ("POST", f"/v1/connections/{conn['id']}/rotate-key", {}),
            ("DELETE", f"/v1/connections/{conn['id']}/ingest-key", None),
            ("PATCH", f"/v1/incidents/{incident['id']}", {"status": "ignored"}),
            ("POST", f"/v1/incidents/{incident['id']}/repro-cases", {"name": "x"}),
        ]
        wrong = []
        for method, path, body in attempts:
            response = self.client.request(method, path, json=body, headers={"Authorization": f"Bearer {other_op}",
                                                                              "Idempotency-Key": uuid.uuid4().hex})
            if response.status_code < 400 or response.status_code >= 500:
                wrong.append((method, path, response.status_code))
        self.assertEqual(wrong, [])
        self.assertEqual(self.get(f"/v1/jobs/{job['id']}").json()["status"], job["status"])
        self.assertEqual(self.get(f"/v1/incidents/{incident['id']}").json()["status"], incident["status"])
        self.assertTrue(self.get("/v1/regression-cases").json()["items"], "the owner's regression case survived the attempts")
        listing = self.get("/v1/connections").json()["items"][0]
        self.assertEqual(listing["id"], conn["id"])

    def test_background_work_and_stored_files_stay_inside_their_workspace(self):
        self.seed()
        other, other_op, _ = self.make_workspace("intruder")
        db = self.db()
        foreign = db.execute("SELECT COUNT(*) FROM runs WHERE workspace_id=?", (other,)).fetchone()[0]
        self.assertEqual(foreign, 0)
        from agentfabric.studio.artifacts import open_store
        store = open_store(self.settings)
        self.assertEqual({ws for ws, _ in store.list()}, {self.workspace}, "sealed bundles exist only under the owning workspace")
        for rel in ("jobs", "runs", "incidents", "connections", "regression-cases", "evaluations", "contracts", "suites"):
            r = self.get(f"/v1/{rel}", key=other_op)
            if r.status_code == 200:
                self.assertEqual(r.json().get("items", []), [], rel)


if __name__ == "__main__":
    unittest.main()
