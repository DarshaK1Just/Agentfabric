"""Phase D: verification contracts, independent provider verification, honest uncertainty, paired trials.

The Stripe adapter is exercised against a LOOPBACK TEST DOUBLE that serves Stripe's documented refund shape. That
proves the adapter's request, parsing and refusal logic. It is not a claim about the real Stripe test environment.
"""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

from agentfabric.studio import contracts as C
from agentfabric.studio.provider_adapters import LedgerProvider, StripeTestProvider
from agentfabric.studio.providers import EffectLedger

from .helpers import StudioCase

TEST_KEY = "sk_test_abcdefgh12345678"


class StripeDouble:
    """Serves GET /v1/refunds/{id} and GET /v1/refunds?payment_intent=; refuses anything else."""

    def __init__(self):
        self.refunds, self.requests, self.fail = {}, [], False
        self.valid_keys, self.account_id, self.account_down = {TEST_KEY}, "acct_1ABCdefGHI", False
        double = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                url = urlparse(self.path)
                double.requests.append(("GET", url.path, self.headers.get("Authorization", "")[:12]))
                if double.fail:
                    return self._send(500, {"error": "boom"})
                if self.headers.get("Authorization", "")[7:] not in double.valid_keys:
                    return self._send(401, {"error": "bad key"})
                if url.path == "/v1/account":
                    return self._send(503, {"error": "down"}) if double.account_down else self._send(200, {"id": double.account_id, "object": "account"})
                if url.path.startswith("/v1/refunds/"):
                    found = double.refunds.get(url.path.rsplit("/", 1)[1])
                    return self._send(200, found) if found else self._send(404, {"error": "missing"})
                if url.path == "/v1/refunds":
                    pi = parse_qs(url.query).get("payment_intent", [None])[0]
                    return self._send(200, {"object": "list", "has_more": False,
                                            "data": [r for r in double.refunds.values() if r["payment_intent"] == pi]})
                self._send(404, {"error": "unknown"})

            def do_POST(self):
                double.requests.append(("POST", self.path, ""))
                self._send(405, {"error": "write attempted"})

            def _send(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def add(self, rid, status, amount=4200, pi="pi_order1234"):
        self.refunds[rid] = {"id": rid, "object": "refund", "status": status, "amount": amount, "currency": "usd", "payment_intent": pi}

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def refund_contract(**over):
    spec = {"contract_version": 1, "description": "A refund the agent reports must exist and have succeeded at the provider",
            "assertions": [
                {"id": "tried-refund", "type": "tool_called", "tool": "issue_refund", "min": 1, "max": 1},
                {"id": "output-shape", "type": "output_schema", "schema": {
                    "type": "object", "required": ["refund_id", "refund_status"],
                    "properties": {"refund_id": {"type": "string"}, "refund_status": {"type": "string"}}}},
                {"id": "claim-true", "type": "claim_matches_provider", "provider": "stripe", "object": "refund",
                 "id_path": "output.refund_id", "claim": "refund_status", "provider_path": "status",
                 "authority": [{"path": "payment_intent", "ref": "args.issue_refund.payment_intent"}]},
                {"id": "receipt", "type": "receipt", "provider": "stripe", "object": "refund", "id_path": "output.refund_id",
                 "authority": [{"path": "payment_intent", "ref": "args.issue_refund.payment_intent"}],
                 "checks": [{"path": "amount", "op": "eq", "value": {"ref": "args.issue_refund.amount"}}]},
                {"id": "no-double-refund", "type": "no_duplicate_effects", "provider": "stripe", "object": "refund",
                 "filter": {"payment_intent": {"ref": "args.issue_refund.payment_intent"}}, "max": 1},
                {"id": "approved", "type": "authorized", "tool": "issue_refund"},
                {"id": "latency", "type": "budget", "metric": "latency_ms", "max": 60000},
            ]}
    spec.update(over)
    return spec


class ValidationTests(unittest.TestCase):
    def bad(self, spec, fragment=""):
        with self.assertRaises(C.ContractError) as ctx:
            C.validate_contract(spec)
        self.assertIn(fragment, ctx.exception.message)

    def test_vocabulary_is_closed_and_nothing_is_executed(self):
        C.validate_contract(refund_contract())
        base = lambda a: {"contract_version": 1, "assertions": [a]}
        self.bad(base({"id": "x", "type": "python", "code": "__import__('os').system('id')"}), "type must be one of")
        self.bad(base({"id": "x", "type": "output_value", "where": {"path": "a", "op": "eval", "value": 1}}), "condition")
        self.bad(base({"id": "x", "type": "output_value", "where": {"path": "a.__class__", "op": "eq", "value": 1}}), "path")
        self.bad(base({"id": "x", "type": "output_value", "where": {"path": "a b", "op": "eq", "value": 1}}), "path")
        self.bad(base({"id": "x", "type": "output_value", "where": {"path": "a", "op": "eq", "value": {"code": "1+1"}}}), "{ref}")
        self.bad(base({"id": "x", "type": "output_schema", "schema": {"pattern": "(a+)+$"}}), "unsupported schema")
        self.bad({"contract_version": 2, "assertions": []}, "contract_version")
        self.bad({"contract_version": 1, "assertions": [], "hook": "x"}, "unknown top-level")
        self.bad(base({"id": "Bad Id", "type": "tool_called", "tool": "t"}), "id must be unique")

    def test_limits(self):
        many = [{"id": f"a{i}", "type": "tool_called", "tool": "t"} for i in range(41)]
        self.bad({"contract_version": 1, "assertions": many}, "1 to 40")
        reads = [{"id": f"p{i}", "type": "provider_state", "provider": "stripe", "object": "refund", "id_literal": "re_aaaaaaaa",
                  "where": {"path": "status", "op": "eq", "value": "succeeded"}} for i in range(21)]
        self.bad({"contract_version": 1, "assertions": reads}, "provider reads")
        deep = cur = {}
        for _ in range(12):
            cur["a"] = {}
            cur = cur["a"]
        self.bad({"contract_version": 1, "assertions": [{"id": "x", "type": "tool_called", "tool": "t"}], "description": deep}, "deeply")


class EvaluatorTests(unittest.TestCase):
    def bundle(self, **over):
        base = {"execution_id": "e", "agent": "a", "revision": "r1", "status": "succeeded", "chain_ok": True, "content_available": True,
                "calls": [{"seq": 2, "tool": "issue_refund", "args": {"amount": 4200}, "result": {}, "error": None, "at": None}],
                "approvals": [{"seq": 1, "tool": "issue_refund", "approved": True, "by": "human"}], "errors": [],
                "output": {"refund_id": "re_aaaaaaaa", "refund_status": "succeeded"}, "finished": True,
                "metrics": {"latency_ms": 100, "cost_usd": None, "tool_calls": 1, "steps": 4, "output_bytes": 50}}
        base.update(over)
        return base

    def run_one(self, assertion, **over):
        spec = {"contract_version": 1, "assertions": [{"id": "a1", **assertion}]}
        C.validate_contract(spec)
        return C.evaluate(spec, self.bundle(**over), {})["assertions"][0]

    def test_schema_tool_args_and_output_assertions(self):
        self.assertEqual(self.run_one({"type": "tool_called", "tool": "issue_refund", "max": 1})["status"], "pass")
        self.assertEqual(self.run_one({"type": "tool_called", "tool": "issue_refund", "max": 0})["status"], "fail")
        self.assertEqual(self.run_one({"type": "tool_not_called", "tool": "delete_account"})["status"], "pass")
        self.assertEqual(self.run_one({"type": "tool_args", "tool": "issue_refund", "where": {"path": "amount", "op": "le", "value": 5000}})["status"], "pass")
        self.assertEqual(self.run_one({"type": "tool_args", "tool": "issue_refund", "where": {"path": "amount", "op": "le", "value": 100}})["status"], "fail")
        schema = {"type": "object", "required": ["refund_id"], "additionalProperties": False, "properties": {"refund_id": {"type": "string"}}}
        bad = self.run_one({"type": "output_schema", "schema": schema})
        self.assertEqual((bad["status"], bad["reason"]), ("fail", "schema_violation"))

    def test_missing_data_is_unknown_never_pass_or_fail(self):
        got = self.run_one({"type": "tool_args", "tool": "issue_refund", "where": {"path": "currency", "op": "eq", "value": "usd"}})
        self.assertEqual((got["status"], got["reason"]), ("unknown", "missing_data"))
        got = self.run_one({"type": "budget", "metric": "cost_usd", "max": 1})
        self.assertEqual((got["status"], got["reason"]), ("unknown", "metric_not_reported"))
        got = self.run_one({"type": "output_value", "where": {"path": "x", "op": "eq", "value": 1}}, content_available=False)
        self.assertEqual((got["status"], got["reason"]), ("unknown", "content_withheld"))
        got = self.run_one({"type": "provider_state", "provider": "stripe", "object": "refund", "id_literal": "re_aaaaaaaa",
                            "where": {"path": "status", "op": "eq", "value": "succeeded"}})
        self.assertEqual((got["status"], got["reason"]), ("unknown", "provider_not_configured"))

    def test_authorization_requires_a_prior_approval_event(self):
        self.assertEqual(self.run_one({"type": "authorized", "tool": "issue_refund"})["status"], "pass")
        late = self.bundle(approvals=[{"seq": 9, "tool": "issue_refund", "approved": True, "by": "x"}])
        spec = {"contract_version": 1, "assertions": [{"id": "a", "type": "authorized", "tool": "issue_refund"}]}
        self.assertEqual(C.evaluate(spec, late, {})["verdict"], "fail")
        denied = self.bundle(approvals=[{"seq": 1, "tool": "issue_refund", "approved": False, "by": "x"}])
        self.assertEqual(C.evaluate(spec, denied, {})["verdict"], "fail")

    def test_broken_evidence_chain_makes_every_assertion_unknown(self):
        spec = refund_contract()
        out = C.evaluate(spec, self.bundle(chain_ok=False), {})
        self.assertEqual(out["verdict"], "inconclusive")
        self.assertTrue(all(a["reason"] == "evidence_integrity" for a in out["assertions"]))

    def test_comparison_is_type_strict(self):
        self.assertFalse(C.compare("eq", "1", 1))
        self.assertFalse(C.compare("eq", True, 1))
        self.assertTrue(C.compare("eq", 1, 1.0))
        self.assertIsNone(C.compare("lt", "a", 1))

    def test_pair_decisions(self):
        mk = lambda v: {"verdict": v}
        self.assertEqual(C.pair_outcome(mk("pass"), mk("fail")), "regression")
        self.assertEqual(C.pair_outcome(mk("fail"), mk("pass")), "improvement")
        self.assertEqual(C.pair_outcome(mk("pass"), mk("inconclusive")), "inconclusive")
        self.assertEqual(C.summarize_pairs(["both_pass"] * 2)["decision"], "insufficient_evidence")
        self.assertEqual(C.summarize_pairs(["both_pass"] * 3)["decision"], "no_regression")
        self.assertEqual(C.summarize_pairs(["both_pass", "both_pass", "regression"])["decision"], "regression")


class ProviderAdapterTests(unittest.TestCase):
    def test_live_and_missing_keys_are_refused_without_any_request(self):
        double = StripeDouble()
        self.addCleanup(double.close)
        for key, fragment in ((None, "no Stripe test key"), ("sk_live_abcdefgh12345678", "not a Stripe test-mode key")):
            provider = StripeTestProvider(key, double.url)
            self.assertEqual(provider.status()["state"], "blocked")
            self.assertIn(fragment, provider.status()["reason"])
            self.assertEqual(provider.get("refund", "re_aaaaaaaa")["reason"], "provider_blocked")
        remote = StripeTestProvider(TEST_KEY, "https://evil.example.com")
        self.assertEqual(remote.status()["state"], "blocked")
        self.assertEqual(double.requests, [])

    def test_adapter_only_issues_gets_and_maps_failures(self):
        double = StripeDouble()
        self.addCleanup(double.close)
        double.add("re_aaaaaaaa", "succeeded")
        provider = StripeTestProvider(TEST_KEY, double.url)
        self.assertEqual(provider.get("refund", "re_aaaaaaaa")["data"]["status"], "succeeded")
        self.assertEqual(provider.get("refund", "re_bbbbbbbb")["status"], "not_found")
        self.assertEqual(provider.get("refund", "../../charges")["reason"], "unsupported_object_or_id")
        self.assertEqual(provider.get("customer", "cus_aaaaaaaa")["reason"], "unsupported_object_or_id")
        self.assertEqual(StripeTestProvider("sk_test_wrongwrong123", double.url).get("refund", "re_aaaaaaaa")["reason"], "provider_auth_rejected")
        double.fail = True
        self.assertEqual(provider.get("refund", "re_aaaaaaaa")["reason"], "provider_http_500")
        self.assertTrue(all(method == "GET" for method, *_ in double.requests))

    def test_ledger_adapter_is_read_only(self):
        import tempfile, os
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.db")
            ledger = EffectLedger(path)
            ledger.apply("refund", "order-1", 4200, effect_key="k1")
            provider = LedgerProvider(path)
            self.assertEqual(len(provider.list("effect", {"subject": "order-1"})["data"]), 1)
            self.assertEqual(provider.get("effect", "k1")["data"]["amount"], 4200)
            self.assertEqual(provider.get("effect", "nope")["status"], "not_found")
            self.assertEqual(provider.list("effect", {"amount": 1})["reason"], "unsupported_filter")
            self.assertEqual(provider.get("effect", "x'; DROP TABLE effects;--")["status"], "not_found")
            self.assertEqual(len(provider.list("effect", {})["data"]), 1)
            self.assertEqual(LedgerProvider(os.path.join(tmp, "absent.db")).status()["state"], "blocked")


class ContractWorkflowTests(StudioCase):
    """Customer-support agent that falsely claims a refund succeeded, verified against the provider."""

    shared_provider_credentials = True  # these tests inject one provider double for the deployment
    def build_providers(self):
        from agentfabric.studio.provider_adapters import load_providers
        self.double = StripeDouble()
        self.addCleanup(self.double.close)
        return load_providers({"AGENTFABRIC_STRIPE_TEST_KEY": TEST_KEY, "AGENTFABRIC_STRIPE_BASE_URL": self.double.url})

    def setUp(self):
        super().setUp()
        self.token = self.post("/v1/connections", {"kind": "python_sdk", "name": "sdk"}).json()["ingest_token"]

    def agent_run(self, execution, *, revision, refund_id="re_aaaaaaaa", claim="succeeded", approved=True, amount=4200, pi="pi_order1234", refunds=1):
        def ev(kind, payload, n):
            return {"execution_id": execution, "event_id": f"{execution}:{n}", "kind": kind,
                    "occurred_at": f"2026-12-01T10:00:{n:02d}.000Z", "agent": "support-bot", "revision": revision, "payload": payload}
        events, n = [ev("execution_started", {}, 1)], 2
        if approved:
            events.append(ev("approval", {"tool": "issue_refund", "approved": True, "by": "manager"}, n))
            n += 1
        for _ in range(refunds):
            events += [ev("tool_call", {"tool": "issue_refund", "args": {"amount": amount, "payment_intent": pi}}, n),
                       ev("tool_result", {"tool": "issue_refund", "result": {"id": refund_id}}, n + 1)]
            n += 2
        events.append(ev("execution_finished", {"status": "succeeded",
                                                "output": {"refund_id": refund_id, "refund_status": claim}}, n))
        r = self.post("/v1/ingest/events", {"events": events}, key=self.token)
        self.assertEqual(r.status_code, 200, r.text)
        return next(e["id"] for e in self.get("/v1/external-executions").json()["items"] if e["external_id"] == execution)

    def register(self, spec=None, name="refund-truth"):
        r = self.post("/v1/contracts", {"name": name, "spec": spec or refund_contract()})
        self.assertIn(r.status_code, (200, 201), r.text)
        return r.json()

    def evaluate(self, contract, execution_id):
        r = self.post(f"/v1/contracts/{contract['id']}/evaluations", {"execution_id": execution_id})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def failing(self, evaluation):
        return {a["id"]: a for a in evaluation["result"]["assertions"] if a["status"] == "fail"}

    def test_false_success_claim_is_caught_by_independent_provider_state(self):
        self.double.add("re_aaaaaaaa", "failed")
        contract = self.register()
        faulty = self.evaluate(contract, self.agent_run("faulty", revision="rev-bad"))
        self.assertEqual(faulty["verdict"], "fail")
        lie = self.failing(faulty)["claim-true"]
        self.assertEqual((lie["reason"], lie["observed"], lie["source"]), ("claim_contradicts_provider", {"provider_says": "failed"}, "independent"))
        self.assertTrue(faulty["result"]["evidence"]["claims_independently_verified"])
        self.assertTrue(faulty["evidence_intact"])
        # the corrected revision's claim is true at the provider
        self.double.add("re_cccccccc", "succeeded", pi="pi_order5678")
        fixed = self.evaluate(contract, self.agent_run("fixed", revision="rev-good", refund_id="re_cccccccc", pi="pi_order5678"))
        self.assertEqual(fixed["verdict"], "pass", self.failing(fixed))
        self.assertEqual(fixed["agent_revision"], "rev-good")
        self.assertNotEqual(fixed["evidence_digest"], faulty["evidence_digest"])

    def test_receipt_that_does_not_exist_or_does_not_match_fails(self):
        contract = self.register()
        ghost = self.evaluate(contract, self.agent_run("ghost", revision="r", refund_id="re_zzzzzzzz"))
        self.assertEqual(self.failing(ghost)["claim-true"]["reason"], "object_not_found_at_provider")
        self.double.add("re_dddddddd", "succeeded", amount=100)
        wrong = self.evaluate(contract, self.agent_run("wrong", revision="r", refund_id="re_dddddddd"))
        self.assertEqual(self.failing(wrong)["receipt"]["reason"], "receipt_mismatch")

    def test_duplicate_effects_are_found_even_when_the_agent_reports_one(self):
        self.double.add("re_eeeeeeee", "succeeded")
        self.double.add("re_ffffffff", "succeeded")  # a second refund against the same payment at the provider
        contract = self.register()
        got = self.evaluate(contract, self.agent_run("dup", revision="r", refund_id="re_eeeeeeee"))
        dup = self.failing(got)["no-double-refund"]
        self.assertEqual((dup["reason"], dup["observed"]), ("duplicate_effects", 2))

    def test_unreachable_provider_is_inconclusive_not_pass(self):
        self.double.add("re_aaaaaaaa", "succeeded")
        contract = self.register()
        eid = self.agent_run("flaky", revision="r")
        self.double.fail = True
        got = self.evaluate(contract, eid)
        self.assertEqual(got["verdict"], "inconclusive")
        reasons = {a["reason"] for a in got["result"]["assertions"] if a["status"] == "unknown"}
        self.assertEqual(reasons, {"provider_http_500"})
        self.assertFalse(got["result"]["evidence"]["claims_independently_verified"])

    def test_missing_approval_and_budget_violations_fail(self):
        self.double.add("re_aaaaaaaa", "succeeded")
        spec = refund_contract()
        spec["assertions"][-1] = {"id": "latency", "type": "budget", "metric": "latency_ms", "max": 1}
        got = self.evaluate(self.register(spec, "strict"), self.agent_run("noapp", revision="r", approved=False))
        self.assertEqual(set(self.failing(got)), {"approved", "latency"})

    def test_contracts_are_immutable_versions_and_evaluations_are_tamper_evident(self):
        v1 = self.register()
        self.assertEqual(self.post("/v1/contracts", {"name": "refund-truth", "spec": refund_contract()}).status_code, 200)  # same digest
        changed = refund_contract()
        changed["assertions"][-1]["max"] = 5
        v2 = self.register(changed)
        self.assertEqual((v1["version"], v2["version"]), (1, 2))
        self.assertNotEqual(v1["digest"], v2["digest"])
        self.assertEqual(self.client.put(f"/v1/contracts/{v1['id']}", json={}, headers=self.hdr()).status_code, 405)
        self.double.add("re_aaaaaaaa", "succeeded")
        got = self.evaluate(v1, self.agent_run("t1", revision="r"))
        self.assertTrue(self.get(f"/v1/contract-evaluations/{got['id']}").json()["evidence_intact"])
        self.conn.execute("UPDATE contract_evaluations SET result_json=replace(result_json,'\"pass\"','\"fail\"') WHERE id=?", (got["id"],))
        # editing a stored provider read or bundle digest breaks the recorded evidence digest
        row = self.conn.execute("SELECT result_json FROM contract_evaluations WHERE id=?", (got["id"],)).fetchone()
        data = json.loads(row["result_json"])
        data["evidence"]["bundle_digest"] = "0" * 64
        self.conn.execute("UPDATE contract_evaluations SET result_json=? WHERE id=?", (json.dumps(data), got["id"]))
        self.assertFalse(self.get(f"/v1/contract-evaluations/{got['id']}").json()["evidence_intact"])

    def test_running_executions_cannot_be_evaluated_and_workspaces_are_isolated(self):
        contract = self.register()
        ev = {"execution_id": "open", "event_id": "open:1", "kind": "execution_started", "occurred_at": "2026-12-01T10:00:01.000Z",
              "agent": "support-bot", "payload": {}}
        self.post("/v1/ingest/events", {"events": [ev]}, key=self.token)
        eid = self.get("/v1/external-executions").json()["items"][0]["id"]
        r = self.post(f"/v1/contracts/{contract['id']}/evaluations", {"execution_id": eid})
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "execution_not_finished"))
        _, other, _ = self.make_workspace("other")
        self.assertEqual(self.get(f"/v1/contracts/{contract['id']}", key=other).status_code, 404)
        self.assertEqual(self.post(f"/v1/contracts/{contract['id']}/evaluations", {"execution_id": eid}, key=self.viewer_key).status_code, 403)

    def test_paired_trials_block_a_regression_and_need_enough_evidence(self):
        self.double.add("re_aaaaaaaa", "succeeded", pi="pi_goodgood1")
        self.double.add("re_bbbbbbbb", "failed", pi="pi_badbadbad")
        contract = self.register()
        good = [self.agent_run(f"b{i}", revision="base", pi="pi_goodgood1") for i in range(3)]
        bad = [self.agent_run(f"c{i}", revision="cand", refund_id="re_bbbbbbbb", pi="pi_badbadbad") for i in range(3)]
        r = self.post(f"/v1/contracts/{contract['id']}/paired-trials", {"baseline_execution_ids": good, "candidate_execution_ids": bad})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["summary"]["decision"], "regression")
        same = self.post(f"/v1/contracts/{contract['id']}/paired-trials", {"baseline_execution_ids": good, "candidate_execution_ids": good}).json()
        self.assertEqual(same["summary"]["decision"], "no_regression")
        thin = self.post(f"/v1/contracts/{contract['id']}/paired-trials", {"baseline_execution_ids": good[:1], "candidate_execution_ids": good[:1]}).json()
        self.assertEqual(thin["summary"]["decision"], "insufficient_evidence")

    def test_invalid_contracts_are_rejected_by_the_api(self):
        r = self.post("/v1/contracts", {"name": "x", "spec": {"contract_version": 1, "assertions": [{"id": "a", "type": "shell", "cmd": "id"}]}})
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "invalid_contract"))

    def test_provider_status_endpoint_reports_blocked_honestly(self):
        items = {p["name"]: p for p in self.get("/v1/providers").json()["items"]}
        self.assertEqual(items["stripe"]["state"], "ready")
        self.assertEqual(items["stripe"]["mode"], "test")


if __name__ == "__main__":
    unittest.main()
