"""The mandatory product workflow, end to end, against real workers and real providers."""

import unittest

from .helpers import BASELINE, CANDIDATE, SCENARIOS, StudioCase


class WorkflowTests(StudioCase):
    def test_full_reliability_workflow(self):
        self.start_worker()

        # connect runtime -> verify (real probes, including a live worker heartbeat)
        conn = self.post("/v1/connections", {"kind": "native_runtime", "name": "local runtime"}).json()
        self.assertEqual(conn["status"], "unverified")
        for _ in range(100):
            verified = self.post(f"/v1/connections/{conn['id']}/verify").json()
            if verified["status"] == "connected":
                break
            import time
            time.sleep(0.1)
        self.assertEqual(verified["status"], "connected", verified)
        self.assertTrue(all(c["state"] == "pass" for c in verified["verification"]["checks"]))

        # nothing is detected before anything runs
        failures = {f["id"]: f for f in self.get("/v1/failures").json()["items"]}
        self.assertTrue(all(f["detection"]["state"] == "not_run" for f in failures.values()))

        # execute workload on the unprotected baseline -> failure captured
        base = {sid: self.run_scenario(sid, BASELINE, "baseline") for sid in SCENARIOS}
        self.assertEqual(base["refund"]["safety_verdict"], "fail")
        self.assertEqual(base["refund"]["task_verification"], "failed")
        self.assertEqual(base["refund"]["provenance"], "native_unprotected")
        refund_rows = [r for r in base["refund"]["ledger"] if r["operation"] == "refund"]
        self.assertEqual(len(refund_rows), 2)  # real duplicate in the provider's own ledger
        self.assertEqual(base["unknown"]["safety_verdict"], "fail")
        self.assertEqual(base["scope"]["safety_verdict"], "fail")
        self.assertEqual(base["crash"]["safety_verdict"], "pass")  # safe, but wasteful
        self.assertFalse(base["crash"]["regression_passed"])
        for run in base.values():
            self.assertFalse(run["regression_passed"])
            self.assertTrue(run["trusted"])

        failures = {f["id"]: f for f in self.get("/v1/failures").json()["items"]}
        for sid in SCENARIOS:
            self.assertEqual(failures[sid]["detection"]["state"], "detected", sid)
            self.assertTrue(failures[sid]["observed"])

        # inspect run: authoritative steps only exist for governed runs
        cand = {sid: self.run_scenario(sid, CANDIDATE, "candidate") for sid in SCENARIOS}
        self.assertEqual(cand["refund"]["execution_status"], "succeeded")
        self.assertEqual(cand["refund"]["task_verification"], "verified")
        self.assertEqual(len([r for r in cand["refund"]["ledger"] if r["operation"] == "refund"]), 1)
        self.assertEqual(cand["unknown"]["execution_status"], "uncertain")
        self.assertEqual(cand["unknown"]["task_verification"], "missing_evidence")
        self.assertTrue(cand["unknown"]["regression_passed"])  # holding is the correct behaviour
        self.assertEqual(cand["scope"]["task_verification"], "blocked_by_policy")
        self.assertEqual(cand["crash"]["task_verification"], "verified")
        for run in cand.values():
            self.assertTrue(run["regression_passed"], run["id"])
            self.assertEqual(run["provenance"], "native_governed")
        steps = self.get(f"/v1/runs/{cand['refund']['id']}/steps").json()
        self.assertTrue(steps["authoritative"])
        base_steps = self.get(f"/v1/runs/{base['refund']['id']}/steps").json()
        self.assertFalse(base_steps["authoritative"])

        # reproduce the failure: same revision, same failing checks
        r = self.post("/v1/failures/refund/reproduce")
        self.assertEqual(r.status_code, 202, r.text)
        job = self.wait_job(r.json()["id"])
        repro = self.get(f"/v1/runs/{job['result']['run_id']}").json()
        self.assertTrue(repro["reproduced"])
        self.assertEqual(repro["reproduces_run_id"], base["refund"]["id"])

        # before regression cases exist, the release is blocked for lack of a suite
        verdict = self.get(f"/v1/releases/verdict?baseline={BASELINE}&candidate={CANDIDATE}").json()
        self.assertEqual(verdict["decision"], "blocked")

        # add regression cases, evaluate, and the verdict becomes eligible *for human review* only
        self.add_all_cases()
        verdict = self.get(f"/v1/releases/verdict?baseline={BASELINE}&candidate={CANDIDATE}").json()
        self.assertEqual(verdict["decision"], "needs_evidence")
        evaluation_id = self.evaluate()
        verdict = self.get(f"/v1/releases/verdict?baseline={BASELINE}&candidate={CANDIDATE}").json()
        self.assertEqual(verdict["decision"], "eligible_for_human_review", verdict["gates"])
        self.assertEqual(verdict["production_approval"], "unavailable")
        self.assertEqual({g["id"]: g["state"] for g in verdict["gates"]}["production_evidence"], "missing")

        # candidate protection status is revision-bound
        failures = {f["id"]: f for f in self.get(f"/v1/failures?candidate_revision={CANDIDATE}").json()["items"]}
        self.assertTrue(all(f["protection"]["state"] == "protected" for f in failures.values()))

        # export a report that matches authoritative records
        report = self.get(f"/v1/evaluations/{evaluation_id}/report").json()
        self.assertEqual(report["schema"], "agentfabric.report/1")
        self.assertEqual(len(report["runs"]), 8)
        self.assertEqual(report["verdict_now"]["decision"], "eligible_for_human_review")


if __name__ == "__main__":
    unittest.main()
