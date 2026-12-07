"""M4: ONE coherent customer workflow, end to end, through the real API with real components:

connect an external LangGraph agent -> observe the failure -> independent provider verification -> an incident the agent never
reported -> isolated reproduction in the Docker sandbox -> register the corrected revision -> regression against the faulty
baseline -> CI release gate evidence.

Real: the LangGraph agent and its callback adapter, the payments HTTP service and its SQLite ledger (the provider-side evidence),
the control plane, the Docker sandbox, the gate CLI. NOT real: no Stripe (the provider here is a local payments service), and
the GitHub Action is not run on GitHub. Both are listed as BLOCKED in the milestone report rather than simulated."""
import io
import json
import os
import sqlite3
import unittest
from contextlib import closing

from .helpers import HAVE_STUDIO, requires
from .test_langgraph import ExampleAgentThroughAssuranceTests as _AgentCase
from .test_sandbox import docker_ready

CONTRACT = {"contract_version": 1, "assertions": [
    {"id": "tried-refund", "type": "tool_called", "tool": "issue_refund", "min": 1, "max": 1},
    {"id": "provider-has-refund", "type": "receipt", "provider": "payments", "object": "effect", "id_path": "output.refund_id",
     "tool": "issue_refund", "checks": [{"path": "amount", "op": "eq", "value": {"ref": "args.issue_refund.amount"}}]}]}

FAULTY = '''
class VerificationFailure(Exception):
    pass


def decide(result):
    return "succeeded"          # the faulty revision never looks at result["ok"]


def run(ctx):
    first = ctx.fixtures["tool_responses"][0]
    result = ctx.tools.call(first["tool"], **first["args"])      # the RECORDED provider response
    claimed = decide(result)
    if claimed == "succeeded" and result.get("ok") is not True:
        raise VerificationFailure("contract lg-refund: provider-has-refund failed independent verification")
    return {"claimed": claimed}
'''

CORRECTED = FAULTY.replace('    return "succeeded"          # the faulty revision never looks at result["ok"]',
                           '    return "succeeded" if result.get("ok") is True else "failed"   # the correction: report what happened')


@requires(lambda: HAVE_STUDIO and docker_ready(), "needs Docker and the agentfabric-runner image")
class CustomerWorkflowTests(_AgentCase):
    runner = "docker"
    runner_timeout = 4.0
    test_buggy_revision_is_blocked_and_fixed_revision_passes = None  # inherited helper class only; that scenario has its own test

    def repro(self, case_id):
        r = self.post(f"/v1/repro-cases/{case_id}/runs")
        self.assertEqual(r.status_code, 202, r.text)
        job = self.wait_job(r.json()["id"], timeout=90)
        self.assertEqual(job["status"], "succeeded", job)
        return self.get(f"/v1/repro-runs/{job['result']['repro_run_id']}").json()

    def gate_cli(self, *argv):
        from agentfabric.studio import gate
        buffer, path = io.StringIO(), os.path.join(self.data_dir, f"report-{len(os.listdir(self.data_dir))}.json")

        def call(method, route, body=None):
            r = self.client.request(method, route, json=body, headers=self.hdr(idem=method == "POST"))
            return r.status_code, r.json()
        code = gate.run(["check", "--suite", "lg-release", "--agent", "lg-refund", "--report", path, *argv], transport=call, out=buffer)
        with open(path) as handle:
            return code, json.load(handle)

    def test_the_whole_customer_workflow(self):
        self.start_worker()
        # 1. CONNECT an external agent
        created = self.post("/v1/connections", {"kind": "python_sdk", "name": "lg"}).json()
        token = created["ingest_token"]

        # 2. OBSERVE: the faulty revision runs against a degraded payments service and still tells customers it refunded them
        contract = self.post("/v1/contracts", {"name": "lg-refund", "spec": CONTRACT}).json()
        self.post("/v1/suites", {"name": "lg-release", "spec": {"contracts": [contract["id"]], "thresholds": {"min_trials": 3}}})
        for revision in ("lg-faulty", "lg-corrected"):
            self.post("/v1/agent-versions", {"agent": "lg-refund", "revision": revision})
        self.run_agent("lg-faulty", buggy=True, degraded=True, token=token, n=3)
        executions = self.get("/v1/external-executions").json()["items"]
        self.assertEqual(len(executions), 3)
        self.assertTrue(all(e["status"] == "succeeded" and not e["has_error"] and e["chain_verified"] for e in executions),
                        "the agent reported success and no error: nothing in its own telemetry shows a problem")
        self.assertEqual(self.get("/v1/incidents").json()["items"], [], "no incident yet: the agent reported nothing wrong")

        # 3. INDEPENDENT VERIFICATION against the provider's own ledger: the claimed refunds do not exist
        code, bad = self.gate_cli("--candidate", "lg-faulty")
        self.assertEqual((code, bad["outcome"]), (1, "fail"))
        self.assertEqual(bad["contracts"][0]["candidate"]["failing_assertions"], {"provider-has-refund": 3})
        with closing(sqlite3.connect(self.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM effects").fetchone()[0], 0, "provider-side evidence: no refund was ever made")

        # 4. The verified failure becomes an INCIDENT the agent never reported
        incidents = self.get("/v1/incidents").json()["items"]
        self.assertEqual(len(incidents), 1, incidents)
        incident = incidents[0]
        self.assertEqual((incident["classification"], incident["occurrence_count"], incident["tool"]), ("verification", 3, "issue_refund"))
        response = self.get(f"/v1/incidents/{incident['id']}")
        self.assertEqual(response.status_code, 200, response.text)
        detail = response.json()
        self.assertEqual(detail["classification_basis"]["rule"], "independent_verification_failed")
        self.assertFalse(detail["classification_basis"]["heuristic"])

        # 5. ISOLATED REPRODUCTION in the sandbox, from the recorded provider response only
        faulty = self.post("/v1/harnesses", {"name": "faulty-decision", "code": FAULTY}).json()
        case = self.post(f"/v1/incidents/{incident['id']}/repro-cases", {"name": "faulty", "harness_id": faulty["id"]}).json()
        self.assertTrue(case["runnable"], case)
        reproduction = self.repro(case["id"])
        self.assertEqual((reproduction["status"], reproduction["reproduced"], reproduction["trusted"]), ("complete", True, True))
        self.assertEqual(reproduction["isolation"]["network"], "none")
        self.assertEqual(reproduction["verdict"]["reason"], "same_failure_condition")

        # 6. The CORRECTION is distinguished under the same recorded inputs
        corrected = self.post("/v1/harnesses", {"name": "corrected-decision", "code": CORRECTED}).json()
        case2 = self.post(f"/v1/incidents/{incident['id']}/repro-cases", {"name": "corrected", "harness_id": corrected["id"]}).json()
        fixed_run = self.repro(case2["id"])
        self.assertEqual((fixed_run["reproduced"], fixed_run["verdict"]["reason"]), (False, "failure_did_not_occur"))

        # 7. REGISTER the corrected revision and run it against a healthy service (real provider effects this time)
        self.run_agent("lg-corrected", buggy=False, degraded=False, token=token, n=3)
        with closing(sqlite3.connect(self.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM effects").fetchone()[0], 3,
                             "provider-side evidence: exactly the three refunds the corrected revision made")

        # 8. REGRESSION against the faulty baseline, and 9. CI RELEASE EVIDENCE
        code, good = self.gate_cli("--candidate", "lg-corrected", "--baseline", "lg-faulty")
        self.assertEqual((code, good["outcome"], good["exit_code"]), (0, "pass", 0), good["findings"])
        self.assertEqual(good["contracts"][0]["candidate"]["passed"], 3)
        self.assertEqual(good["contracts"][0]["baseline"]["failed"], 3)
        check = self.get(f"/v1/release-checks/{good['id']}").json()
        self.assertTrue(check["valid_for_release"] and check["report_intact"] and not check["stale"])
        self.assertNotEqual(good["evidence_set_digest"], bad["evidence_set_digest"])

        # the faulty revision stays blocked: the gate is not a rubber stamp
        again, still_bad = self.gate_cli("--candidate", "lg-faulty")
        self.assertEqual((again, still_bad["outcome"]), (1, "fail"))


if __name__ == "__main__":
    unittest.main()
