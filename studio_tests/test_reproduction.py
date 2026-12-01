"""Phase C acceptance: an external agent's failure is captured, reproduced in isolation, and judged honestly."""

import json
import unittest
from contextlib import closing
import sqlite3

from .helpers import HAVE_STUDIO, requires
from .test_incidents import IncidentCase
from .test_sandbox import docker_ready

BUGGY = '''
def refund_policy(order):
    if order["status"] == "processing":
        raise RuntimeError("cannot refund an order that is still processing")
    return order["amount"]


def run(ctx):
    first = ctx.fixtures["tool_responses"][0]
    order = ctx.tools.call(first["tool"], **first["args"])   # the RECORDED lookup response
    return {"refunded": refund_policy(order)}
'''

FIXED = '''
def refund_policy(order):
    if order["status"] == "processing":
        return None          # the fix: defer instead of failing
    return order["amount"]


def run(ctx):
    first = ctx.fixtures["tool_responses"][0]
    order = ctx.tools.call(first["tool"], **first["args"])
    amount = refund_policy(order)
    return {"refunded": amount, "deferred": amount is None}
'''


@requires(lambda: HAVE_STUDIO and docker_ready(), "needs Docker and the agentfabric-runner image")
class ReproductionAcceptanceTests(IncidentCase):
    runner = "docker"
    runner_timeout = 4.0

    def setUp(self):
        super().setUp()
        self.start_worker()
        self.failed_run("fail-1", "RuntimeError", "cannot refund an order that is still processing", tool="issue_refund",
                        args={"order_id": "A-102"}, call_result={"order_id": "A-102", "status": "processing", "amount": 7300})
        self.incident = self.incidents()[0]

    def case_for(self, code, name):
        harness = self.post("/v1/harnesses", {"name": name, "code": code}).json()
        return self.post(f"/v1/incidents/{self.incident['id']}/repro-cases", {"name": name, "harness_id": harness["id"]}).json()

    def repro(self, case_id):
        r = self.post(f"/v1/repro-cases/{case_id}/runs")
        self.assertEqual(r.status_code, 202, r.text)
        job = self.wait_job(r.json()["id"], timeout=90)
        self.assertEqual(job["status"], "succeeded", job)
        return self.get(f"/v1/repro-runs/{job['result']['repro_run_id']}").json()

    def test_a_captured_failure_is_reproduced_in_isolation_and_a_fix_is_distinguished(self):
        capabilities = self.get("/v1/runtime/capabilities").json()
        self.assertEqual((capabilities["runner"]["mode"], capabilities["runner"]["available"]), ("docker", True))
        case = self.case_for(BUGGY, "refund-policy-buggy")
        self.assertTrue(case["runnable"])
        self.assertEqual(case["expected"]["error_type"], "RuntimeError")

        run = self.repro(case["id"])
        self.assertEqual((run["status"], run["reproduced"], run["trusted"]), ("complete", True, True))
        self.assertEqual(run["verdict"]["reason"], "same_failure_condition")
        self.assertEqual(run["isolation"]["network"], "none")
        self.assertEqual(run["probes"], {"uid": 65534, "network_blocked": True, "rootfs_writable": False, "workdir_writable": False})
        self.assertEqual([c["tool"] for c in run["tool_calls"]], ["lookup_order"])  # only the recorded response was used
        self.assertEqual(len(run["harness_digest"]), 64)

        fixed = self.repro(self.case_for(FIXED, "refund-policy-fixed")["id"])
        self.assertEqual((fixed["status"], fixed["reproduced"]), ("complete", False))
        self.assertEqual(fixed["verdict"]["reason"], "failure_did_not_occur")  # under the same recorded inputs

        detail = self.get(f"/v1/incidents/{self.incident['id']}").json()
        statements = [h["statement"] for h in detail["hypotheses"] if h["id"] == "obs-reproduction"]
        self.assertEqual(len(statements), 1)
        self.assertIn("did not reproduce", statements[0])  # the latest run is the fixed harness
        self.assertEqual(len(detail["repro_runs"]), 2)
        self.assertNotIn("root cause confirmed", json.dumps(detail).lower())

    def test_editing_a_fixture_invalidates_earlier_results(self):
        case = self.case_for(BUGGY, "versioned")
        first = self.repro(case["id"])
        self.assertTrue(first["reproduced"])
        v2 = self.post(f"/v1/repro-cases/{case['id']}/versions", {"tool_responses": [
            {"tool": "lookup_order", "args": {"order_id": "A-102"}, "result": {"status": "shipped", "amount": 7300}}],
            "note": "order had shipped"}).json()
        second = self.repro(v2["id"])
        self.assertEqual((second["reproduced"], second["verdict"]["reason"]), (False, "failure_did_not_occur"))
        detail = self.get(f"/v1/incidents/{self.incident['id']}").json()
        flags = {r["id"]: r["superseded"] for r in detail["repro_runs"]}
        self.assertTrue(flags[first["id"]])  # the v1 result still exists, clearly marked as belonging to an older version
        self.assertFalse(flags[second["id"]])
        fact = next(h for h in detail["hypotheses"] if h["id"] == "obs-reproduction")
        self.assertIn(second["id"], fact["statement"])  # the incident reflects the latest version only
        self.assertIn("did not reproduce", fact["statement"])

    def test_a_different_failure_is_not_counted_as_a_reproduction(self):
        other = BUGGY.replace("cannot refund an order that is still processing", "something else entirely broke")
        run = self.repro(self.case_for(other, "other-failure")["id"])
        self.assertEqual((run["reproduced"], run["verdict"]["reason"]), (False, "different_failure"))
        self.assertEqual(run["verdict"]["observed"]["error_message"], "something else entirely broke")

    def test_unrecorded_calls_timeouts_and_network_attempts_are_inconclusive_or_contained(self):
        missing = self.repro(self.case_for("def run(ctx):\n    return ctx.tools.call('never_recorded')\n", "missing")["id"])
        self.assertEqual((missing["status"], missing["reproduced"], missing["error_code"]), ("failed", None, "missing_recorded_response"))
        slow = self.repro(self.case_for("def run(ctx):\n    while True:\n        pass\n", "slow")["id"])
        self.assertEqual((slow["status"], slow["reproduced"], slow["error_code"]), ("failed", None, "timeout"))
        net = self.repro(self.case_for("import socket\ndef run(ctx):\n    socket.create_connection(('1.1.1.1', 80), 2)\n", "net")["id"])
        self.assertEqual(net["reproduced"], False)  # the attempt failed inside the sandbox...
        self.assertTrue(net["probes"]["network_blocked"])  # ...and the run proves the network was blocked

    def test_tampered_reproduction_evidence_is_detected(self):
        run = self.repro(self.case_for(BUGGY, "tamper")["id"])
        with closing(sqlite3.connect(self.settings.control_db)) as db:
            payload = json.loads(db.execute("SELECT payload_json FROM repro_runs WHERE id=?", (run["id"],)).fetchone()[0])
            payload["verdict"]["reproduced"] = True
            payload["verdict"]["reason"] = "forged"
            db.execute("UPDATE repro_runs SET payload_json=? WHERE id=?", (json.dumps(payload), run["id"]))
            db.commit()
        seen = self.get(f"/v1/repro-runs/{run['id']}").json()
        self.assertFalse(seen["trusted"])
        self.assertIsNone(seen["reproduced"])
        self.assertEqual(seen["error_code"], "evidence_corrupt")

    def test_runs_are_idempotent_audited_and_workspace_scoped(self):
        case = self.case_for(BUGGY, "idem")
        first = self.post(f"/v1/repro-cases/{case['id']}/runs", idem="repro-key-123456")
        again = self.post(f"/v1/repro-cases/{case['id']}/runs", idem="repro-key-123456")
        self.assertEqual((first.status_code, again.status_code, again.json()["replayed"]), (202, 200, True))
        self.assertEqual(first.json()["id"], again.json()["id"])
        self.wait_job(first.json()["id"], timeout=60)
        self.assertEqual(len(self.get("/v1/jobs").json()["items"]), 1)
        _, other_key, _ = self.make_workspace("other")
        run_id = self.get(f"/v1/jobs/{first.json()['id']}").json()["result"]["repro_run_id"]
        self.assertEqual(self.get(f"/v1/repro-runs/{run_id}", key=other_key).status_code, 404)
        self.assertEqual(self.post(f"/v1/repro-cases/{case['id']}/runs", key=other_key).status_code, 404)
        actions = [a["action"] for a in self.get("/v1/audit").json()["items"]]
        for action in ("harness.register", "repro_case.create", "repro_case.run"):
            self.assertIn(action, actions)


if __name__ == "__main__":
    unittest.main()
