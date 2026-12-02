"""AF-A02 / A03 / A04 / A05 as understood from their one-line descriptions. The independent reproducers were NOT available to
me, so these are my own regression tests; the findings are not claimed fixed until the original reproducers are rerun."""
import json
import unittest

from .helpers import StudioCase, has_module, secrets_required, studio_required
from .test_contracts import TEST_KEY, refund_contract
from .test_release import ReleaseCase

if has_module("fastapi"):
    from agentfabric.studio import contract_service as cs
    from agentfabric.studio.auth import create_key
    from agentfabric.studio.util import sha256_json


class CorrectionCase(ReleaseCase):
    def contract(self, spec=None, name="refund-truth"):
        return self.post("/v1/contracts", {"name": name, "spec": spec or refund_contract()}).json()

    def evaluate(self, contract, execution_id):
        r = self.post(f"/v1/contracts/{contract['id']}/evaluations", {"execution_id": execution_id})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def executions(self):
        return [i["id"] for i in self.get("/v1/external-executions").json()["items"]]

    def row(self, evaluation_id):
        return self.dbx.execute("SELECT * FROM contract_evaluations WHERE id=?", (evaluation_id,)).fetchone()

    def setUp(self):
        super().setUp()
        self.dbx = self.db()


class EvaluationDigestTests(CorrectionCase):
    """A02: the digest covers the COMPLETE result, not just the bundle and provider reads."""

    def test_a_fresh_evaluation_carries_a_versioned_digest_over_its_complete_result(self):
        self.run_agent("rev-a")
        ev = self.evaluate(self.contract(), self.executions()[0])
        self.assertEqual((ev["digest_version"], ev["evidence_intact"]), (2, True))
        self.assertTrue(ev["result_digest"])
        identity = ev["result"]["execution"]
        self.assertEqual(set(identity) >= {"id", "agent", "revision", "head_hash", "event_count", "commitment_version"}, True)

    def test_changing_any_part_of_the_stored_verdict_is_detected(self):
        self.run_agent("rev-bad", honest=False)
        self.run_agent("rev-bad", honest=False)
        first, second = sorted(self.executions())
        ev = self.evaluate(self.contract(), first)
        self.assertEqual(ev["verdict"], "fail")
        for label, sql, args in (
            ("verdict column", "UPDATE contract_evaluations SET verdict='pass' WHERE id=?", ()),
            ("agent revision", "UPDATE contract_evaluations SET agent_revision='rev-forged' WHERE id=?", ()),
            ("contract digest", "UPDATE contract_evaluations SET contract_digest=? WHERE id=?", ("0" * 64,)),
            ("execution id", "UPDATE contract_evaluations SET execution_id=? WHERE id=?", (second,)),
        ):
            with self.subTest(label):
                self.dbx.execute("DELETE FROM contract_evaluations")
                ev = self.evaluate(self.contract(), first)
                self.dbx.execute(sql, (*args, ev["id"]))
                self.assertFalse(cs.evaluation_intact(self.row(ev["id"])), label)

    def test_flipping_an_assertion_inside_the_stored_result_is_detected_although_the_old_digest_would_not_notice(self):
        self.run_agent("rev-bad", honest=False)
        ev = self.evaluate(self.contract(), self.executions()[0])
        result = json.loads(self.row(ev["id"])["result_json"])
        legacy_digest = sha256_json({"contract": ev["result"]["contract"]["digest"], "bundle": result["evidence"]["bundle_digest"],
                                     "reads": result["provider_reads"]})
        for a in result["assertions"]:
            if a["status"] == "fail":
                a["status"], a["reason"] = "pass", None
        result["verdict"] = "pass"
        self.dbx.execute("UPDATE contract_evaluations SET result_json=?, verdict='pass' WHERE id=?", (json.dumps(result), ev["id"]))
        self.assertEqual(sha256_json({"contract": result["contract"]["digest"], "bundle": result["evidence"]["bundle_digest"],
                                      "reads": result["provider_reads"]}), legacy_digest, "the v1 digest cannot see this forgery")
        view = self.get(f"/v1/contract-evaluations/{ev['id']}").json()
        self.assertFalse(view["evidence_intact"])

    def test_version_1_evaluations_are_never_reported_intact(self):
        self.run_agent("rev-a")
        ev = self.evaluate(self.contract(), self.executions()[0])
        self.dbx.execute("UPDATE contract_evaluations SET digest_version=1, result_digest=NULL WHERE id=?", (ev["id"],))
        self.assertFalse(self.get(f"/v1/contract-evaluations/{ev['id']}").json()["evidence_intact"])

    def test_a_release_report_is_invalidated_when_an_evaluation_it_was_built_from_is_altered(self):
        self.suite()
        self.version("rev-ok")
        for _ in range(3):
            self.run_agent("rev-ok")
        code, report, _ = self.gate("--candidate", "rev-ok")
        self.assertEqual((code, report["outcome"]), (0, "pass"))
        check_id = report["id"]
        self.assertTrue(self.get(f"/v1/release-checks/{check_id}").json()["valid_for_release"])
        victim = self.dbx.execute("SELECT id, result_json FROM contract_evaluations LIMIT 1").fetchone()
        result = json.loads(victim["result_json"])
        result["assertions"][0]["observed"] = "forged"
        self.dbx.execute("UPDATE contract_evaluations SET result_json=? WHERE id=?", (json.dumps(result), victim["id"]))
        after = self.get(f"/v1/release-checks/{check_id}").json()
        self.assertFalse(after["report_intact"])
        self.assertFalse(after["valid_for_release"])


class RequestedBaselineTests(CorrectionCase):
    """A04: an explicitly requested regression comparison cannot pass without usable baseline evidence."""

    def prepare(self, baseline_runs, **thresholds):
        self.suite(min_trials=2, **thresholds)
        self.version("rev-base")
        self.version("rev-cand")
        for _ in range(baseline_runs):
            self.run_agent("rev-base")
        for _ in range(3):
            self.run_agent("rev-cand")

    def test_a_baseline_with_no_finished_executions_is_insufficient_evidence_not_a_pass(self):
        self.prepare(0)
        code, report, _ = self.gate("--candidate", "rev-cand", "--baseline", "rev-base")
        self.assertEqual((code, report["outcome"]), (3, "insufficient_evidence"))
        self.assertIn("regression comparison requested", " ".join(report["findings"]))

    def test_a_baseline_below_the_minimum_is_insufficient_evidence(self):
        self.prepare(1)
        code, report, _ = self.gate("--candidate", "rev-cand", "--baseline", "rev-base")
        self.assertEqual((code, report["outcome"]), (3, "insufficient_evidence"))

    def test_a_sufficient_baseline_lets_the_comparison_pass(self):
        self.prepare(2)
        code, report, _ = self.gate("--candidate", "rev-cand", "--baseline", "rev-base")
        self.assertEqual((code, report["outcome"]), (0, "pass"))

    def test_without_a_requested_baseline_the_check_is_unchanged(self):
        self.prepare(0)
        code, report, _ = self.gate("--candidate", "rev-cand")
        self.assertEqual((code, report["outcome"]), (0, "pass"))


class InformationalContractTests(CorrectionCase):
    """A05: a contract with no mandatory assertion establishes nothing and cannot carry a release."""
    OPTIONAL = {"contract_version": 1, "assertions": [{"id": "fyi", "type": "tool_called", "tool": "issue_refund", "min": 1, "mandatory": False}]}

    def test_the_evaluation_says_it_is_informational(self):
        self.run_agent("rev-a")
        ev = self.evaluate(self.contract(self.OPTIONAL, "fyi-only"), self.executions()[0])
        self.assertEqual((ev["result"]["assurance"], ev["result"]["mandatory_assertions"]), ("informational", 0))

    def test_a_suite_cannot_pin_an_informational_contract(self):
        contract = self.contract(self.OPTIONAL, "fyi-only")
        r = self.post("/v1/suites", {"name": "s", "spec": {"contracts": [contract["id"]], "thresholds": {}}})
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "contract_not_assurance_capable"))

    def test_a_suite_that_already_pins_one_yields_insufficient_evidence_never_pass(self):
        self.version("rev-a")
        for _ in range(3):
            self.run_agent("rev-a")
        contract = self.contract(self.OPTIONAL, "fyi-only")
        normal = {"contracts": [{"id": contract["id"], "digest": contract["digest"]}],
                  "thresholds": {"min_trials": 1, "min_pass_rate": 1.0, "max_regression": 0.0, "max_inconclusive": 0}, "description": None}
        self.dbx.execute("INSERT INTO suites(id,workspace_id,name,version,spec_json,digest,created_at) VALUES (?,?,?,?,?,?,?)",
                         ("sui_legacy", self.workspace, "support-release", 1, json.dumps(normal, sort_keys=True), sha256_json(normal), "2026-12-01T00:00:00Z"))
        code, report, _ = self.gate("--candidate", "rev-a")
        self.assertEqual((code, report["outcome"]), (3, "insufficient_evidence"))
        self.assertIn("no mandatory assertion", " ".join(report["findings"]))


class ScopedProviderCredentialTests(CorrectionCase):
    """A03 (credential scope): one workspace's evaluation is never verified with a deployment-wide or another tenant's key."""
    shared_provider_credentials = False
    secret_keys = None

    def test_without_its_own_credential_a_workspace_cannot_use_the_deployments_provider_key(self):
        states = {i["name"]: i for i in self.get("/v1/providers").json()["items"]}
        self.assertEqual(states["stripe"]["state"], "blocked")
        self.assertIn("this workspace has not stored", states["stripe"]["reason"])
        self.suite()
        self.version("rev-a")
        for _ in range(3):
            self.run_agent("rev-a")
        code, report, _ = self.gate("--candidate", "rev-a")
        self.assertEqual((code, report["outcome"]), (2, "blocked"), "independent verification is unavailable, so the gate blocks")


@secrets_required
class WorkspaceCredentialIsolationTests(CorrectionCase):
    shared_provider_credentials = False
    secret_keys = "k1:" + __import__("base64").urlsafe_b64encode(b"0" * 32).decode().rstrip("=")

    def test_each_workspace_verifies_only_with_its_own_stored_credential(self):
        _, admin = create_key(self.conn, self.workspace, "operator", "a", permissions=["secrets"])
        self.assertEqual(self.client.put("/v1/secrets/stripe_test_key", json={"kind": "stripe_test_key", "value": TEST_KEY},
                                         headers={"Authorization": f"Bearer {admin}"}).status_code, 200)
        other, other_op, _ = self.make_workspace("neighbour")
        mine = {i["name"]: i["state"] for i in self.get("/v1/providers").json()["items"]}
        theirs = {i["name"]: i["state"] for i in self.get("/v1/providers", key=other_op).json()["items"]}
        self.assertEqual((mine["stripe"], theirs["stripe"]), ("ready", "blocked"))
        spec = refund_contract()
        for item in spec["assertions"]:
            if item["type"] in ("receipt", "claim_matches_provider"):
                item.update(provider_account=self.double.account_id, environment="test")  # high assurance: the expected identity is declared
        contract = self.post("/v1/contracts", {"name": "refund-truth", "spec": spec}).json()
        self.post("/v1/suites", {"name": "support-release", "spec": {"contracts": [contract["id"]], "thresholds": {}}})
        self.version("rev-a")
        for _ in range(3):
            self.run_agent("rev-a")
        code, report, _ = self.gate("--candidate", "rev-a")
        self.assertEqual((code, report["outcome"]), (0, "pass"), "the workspace's own credential verifies its evidence")


if __name__ == "__main__":
    unittest.main()
