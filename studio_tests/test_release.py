"""Phase E: agent versions, regression suites, revision-bound release checks, and the CI gate.

Acceptance: an introduced regression fails the gate, the fix passes with new revision-bound evidence.
Provider verification uses the loopback Stripe test double from test_contracts (see its docstring for what that does
and does not prove).
"""
import io
import json
import os
import tempfile
import unittest

from agentfabric.studio import gate
from agentfabric.studio import release as rel

from .helpers import StudioCase
from .test_contracts import TEST_KEY, StripeDouble, refund_contract


class ReleaseCase(StudioCase):
    stripe_key = TEST_KEY

    shared_provider_credentials = True  # these tests inject one provider double for the deployment
    def build_providers(self):
        from agentfabric.studio.provider_adapters import load_providers
        self.double = StripeDouble()
        self.addCleanup(self.double.close)
        env = {"AGENTFABRIC_STRIPE_BASE_URL": self.double.url}
        if self.stripe_key:
            env["AGENTFABRIC_STRIPE_TEST_KEY"] = self.stripe_key
        return load_providers(env)

    def setUp(self):
        super().setUp()
        self.token = self.post("/v1/connections", {"kind": "python_sdk", "name": "sdk"}).json()["ingest_token"]
        self.seq = 0

    # ---- evidence: one finished execution of the support agent per call
    def run_agent(self, revision, *, honest=True):
        self.seq += 1
        execution, pi, refund = f"x{self.seq}", f"pi_run{self.seq:06d}", f"re_run{self.seq:06d}"
        if honest:
            self.double.add(refund, "succeeded", pi=pi)
        else:
            self.double.add(refund, "failed", pi=pi)  # the agent will still claim success
        ev = lambda kind, payload, n: {"execution_id": execution, "event_id": f"{execution}:{n}", "kind": kind, "agent": "support-bot",
                                        "revision": revision, "occurred_at": f"2026-12-01T10:00:{n:02d}.000Z", "payload": payload}
        events = [ev("execution_started", {}, 1), ev("approval", {"tool": "issue_refund", "approved": True, "by": "mgr"}, 2),
                  ev("tool_call", {"tool": "issue_refund", "args": {"amount": 4200, "payment_intent": pi}}, 3),
                  ev("tool_result", {"tool": "issue_refund", "result": {"id": refund}}, 4),
                  ev("execution_finished", {"status": "succeeded", "output": {"refund_id": refund, "refund_status": "succeeded"}}, 5)]
        self.assertEqual(self.post("/v1/ingest/events", {"events": events}, key=self.token).status_code, 200)

    def version(self, revision, **identity):
        r = self.post("/v1/agent-versions", {"agent": "support-bot", "revision": revision, **identity})
        self.assertIn(r.status_code, (200, 201), r.text)
        return r.json()

    def suite(self, **thresholds):
        contract = self.post("/v1/contracts", {"name": "refund-truth", "spec": refund_contract()}).json()
        r = self.post("/v1/suites", {"name": "support-release", "spec": {"contracts": [contract["id"]], "thresholds": thresholds}})
        self.assertIn(r.status_code, (200, 201), r.text)
        return r.json()

    def transport(self):
        def call(method, path, body=None):
            r = self.client.request(method, path, json=body, headers=self.hdr(idem=method == "POST"))
            return r.status_code, r.json()
        return call

    def gate(self, *argv):
        buffer, path = io.StringIO(), os.path.join(self.data_dir, "report.json")
        code = gate.run(["check", "--suite", "support-release", "--agent", "support-bot", "--report", path, *argv],
                        transport=self.transport(), out=buffer)
        report = None
        if os.path.exists(path):
            with open(path) as handle:
                report = json.load(handle)
        return code, report, buffer.getvalue()


class VersionAndSuiteTests(ReleaseCase):
    def test_versions_are_immutable_and_validated(self):
        a = self.version("abc1234", commit_sha="abc1234", config_digest="sha256:" + "a" * 64)
        self.assertEqual(self.version("abc1234", commit_sha="abc1234", config_digest="sha256:" + "a" * 64)["id"], a["id"])
        clash = self.post("/v1/agent-versions", {"agent": "support-bot", "revision": "abc1234", "commit_sha": "def5678"})
        self.assertEqual((clash.status_code, clash.json()["error"]["code"]), (409, "version_conflict"))
        for bad in ({"commit_sha": "not-a-sha!"}, {"config_digest": "sha256:xyz"}):
            self.assertEqual(self.post("/v1/agent-versions", {"agent": "support-bot", "revision": "r2", **bad}).status_code, 422)

    def test_suite_pins_contracts_by_digest_and_validates_thresholds(self):
        suite = self.suite(min_trials=2)
        self.assertEqual(len(suite["spec"]["contracts"][0]["digest"]), 64)
        self.assertEqual(suite["spec"]["thresholds"]["min_trials"], 2)
        cid = suite["spec"]["contracts"][0]["id"]
        for bad in ({"min_pass_rate": 2}, {"min_trials": 0}, {"unknown": 1}):
            r = self.post("/v1/suites", {"name": "s2", "spec": {"contracts": [cid], "thresholds": bad}})
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "invalid_suite"), bad)
        self.assertEqual(self.post("/v1/suites", {"name": "s3", "spec": {"contracts": ["ctr_nope"]}}).status_code, 422)


class ReleaseGateTests(ReleaseCase):
    def test_regression_fails_the_gate_and_the_fix_passes_with_new_revision_bound_evidence(self):
        self.suite()
        for rev in ("rev-1-good", "rev-2-bad", "rev-3-fix"):
            self.version(rev)
        for _ in range(3):
            self.run_agent("rev-1-good")
            self.run_agent("rev-2-bad", honest=False)
            self.run_agent("rev-3-fix")
        code, bad, text = self.gate("--candidate", "rev-2-bad", "--baseline", "rev-1-good")
        self.assertEqual((code, bad["outcome"], bad["exit_code"]), (1, "fail", 1), text)
        self.assertIn("regression", " ".join(bad["findings"]))
        self.assertIn("FAIL", text)
        self.assertEqual(bad["contracts"][0]["candidate"]["failing_assertions"].get("claim-true"), 3)
        code, good, _ = self.gate("--candidate", "rev-3-fix", "--baseline", "rev-1-good")
        self.assertEqual((code, good["outcome"]), (0, "pass"))
        self.assertNotEqual(good["evidence_set_digest"], bad["evidence_set_digest"])
        self.assertEqual(good["candidate"]["revision"], "rev-3-fix")
        self.assertEqual(good["contracts"][0]["candidate"]["trials"], 3)
        self.assertEqual(good["schema"], rel.REPORT_SCHEMA)

    def test_too_little_evidence_is_not_a_pass(self):
        self.suite(min_trials=3)
        self.version("thin")
        self.run_agent("thin")
        self.run_agent("thin")
        code, report, _ = self.gate("--candidate", "thin")
        self.assertEqual((code, report["outcome"]), (3, "insufficient_evidence"))
        self.assertIn("need 3", report["findings"][0])

    def test_evidence_is_bound_to_the_revision(self):
        self.suite()
        self.version("only-bad")
        self.version("brand-new")
        for _ in range(3):
            self.run_agent("only-bad", honest=False)
        code, report, _ = self.gate("--candidate", "brand-new")  # clean evidence for another revision does not transfer
        self.assertEqual((code, report["outcome"]), (3, "insufficient_evidence"))
        self.assertEqual(report["contracts"][0]["candidate"]["trials"], 0)

    def test_unavailable_independent_verification_blocks_rather_than_passes(self):
        self.suite()
        self.version("v")
        for _ in range(3):
            self.run_agent("v")
        self.double.fail = True  # provider unreachable: every verdict is inconclusive, none is invented
        code, report, _ = self.gate("--candidate", "v")
        self.assertEqual(code, 3)  # unreachable (not blocked by configuration): insufficient evidence
        self.assertEqual(report["outcome"], "insufficient_evidence")

    def test_unregistered_revision_blocks(self):
        self.suite()
        code, report, text = self.gate("--candidate", "never-registered")
        self.assertEqual((code, report["outcome"]), (2, "blocked"))
        self.assertIn("not registered", text)

    def test_a_check_goes_stale_when_new_evidence_arrives_and_detects_tampering(self):
        self.suite()
        self.version("cand")
        for _ in range(3):
            self.run_agent("cand")
        _, report, _ = self.gate("--candidate", "cand")
        check_id = report["id"]
        fresh = self.get(f"/v1/release-checks/{check_id}").json()
        self.assertEqual((fresh["outcome"], fresh["stale"], fresh["valid_for_release"]), ("pass", False, True))
        self.run_agent("cand", honest=False)  # a new finished execution of the same revision
        now = self.get(f"/v1/release-checks/{check_id}").json()
        self.assertEqual((now["stale"], now["valid_for_release"]), (True, False))
        self.conn.execute("UPDATE release_checks SET report_json=replace(report_json,'\"pass\"','\"fail\"') WHERE id=?", (check_id,))
        self.assertFalse(self.get(f"/v1/release-checks/{check_id}").json()["report_intact"])

    def test_api_boundaries(self):
        self.suite()
        v = self.version("a")
        other = self.post("/v1/agent-versions", {"agent": "other-bot", "revision": "b"}).json()
        suite_id = self.get("/v1/suites").json()["items"][0]["id"]
        mismatch = self.post("/v1/release-checks", {"suite_id": suite_id, "candidate_version_id": v["id"], "baseline_version_id": other["id"]})
        self.assertEqual(mismatch.json()["error"]["code"], "invalid_pair")
        self.assertEqual(self.post("/v1/release-checks", {"suite_id": suite_id, "candidate_version_id": v["id"]}, key=self.viewer_key).status_code, 403)
        _, other_key, _ = self.make_workspace("other")
        self.assertEqual(self.post("/v1/release-checks", {"suite_id": suite_id, "candidate_version_id": v["id"]}, key=other_key).status_code, 404)


class BlockedProviderTests(ReleaseCase):
    stripe_key = None  # no Stripe test key configured

    def test_missing_credentials_report_blocked(self):
        self.suite()
        self.version("v")
        for _ in range(3):
            self.run_agent("v")
        code, report, _ = self.gate("--candidate", "v")
        self.assertEqual((code, report["outcome"]), (2, "blocked"))
        self.assertIn("provider_blocked", report["findings"][0])


class GateCliTests(unittest.TestCase):
    def test_key_is_never_taken_from_argv_and_errors_exit_4(self):
        os.environ.pop("AF_TEST_KEY_ABSENT", None)
        err = io.StringIO()
        import contextlib
        with contextlib.redirect_stderr(err):
            code = gate.run(["--api", "http://127.0.0.1:1", "--key-env", "AF_TEST_KEY_ABSENT", "check", "--suite", "s", "--agent", "a", "--candidate", "c"])
        self.assertEqual(code, 4)
        self.assertIn("environment variable", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            gate.run(["--api", "http://x", "check", "--suite", "s", "--agent", "a", "--candidate", "c", "--key", "secret"])

    def test_unreachable_api_is_a_gate_error(self):
        os.environ["AF_TEST_KEY"] = "afk_x"
        import contextlib
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.run(["--api", "http://127.0.0.1:1", "--key-env", "AF_TEST_KEY", "check", "--suite", "s", "--agent", "a", "--candidate", "c"]), 4)


if __name__ == "__main__":
    unittest.main()
