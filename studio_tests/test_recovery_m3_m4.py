"""Encrypted backup and restore preserve observation, connector and verification history through migration 24."""
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from .helpers import has_module, secrets_required, studio_required
from .test_backup_encryption import K1
from .test_connectors import ORDERS, TOKEN
from .test_evidence_gaps import GapCase
from .test_intelligence import sid, sp, tid

if has_module("fastapi"):
    from agentfabric.studio import __main__ as cli
    from agentfabric.studio.api import create_app
    from agentfabric.studio.config import Settings
    from fastapi.testclient import TestClient


@secrets_required
@studio_required
class RecoveryOfConnectorAndVerificationEvidenceTests(GapCase):
    def test_backup_and_restore_keep_observations_invalidations_verification_evidence_and_plans(self):
        auth = {"Authorization": f"Bearer {self.admin}"}
        self.post(f"/v1/connectors/{self.cid}/pull", key=self.admin)
        # history worth preserving: a credential rotation invalidates the connector, which is then verified and granted again
        self.client.patch(f"/v1/connectors/{self.cid}", json={"credential": TOKEN}, headers=auth)
        self.post(f"/v1/connectors/{self.cid}/pull", key=self.admin)
        self.post(f"/v1/connectors/{self.cid}/grant", {"level": "L2"}, key=self.admin)
        self.post(f"/v1/connectors/{self.cid}/verify", key=self.admin)
        self.post(f"/v1/connectors/{self.cid}/grant", {"level": "L3"}, key=self.admin)
        binding = self.bind()
        self.ok_trace(1, "ord_0003")
        plan = self.make_plan(1)
        step = next(s for s in plan["plan"]["steps"] if s["action"] == "readonly_provider_read")
        self.assertEqual(self.approve(plan["plan"]["plan_id"], step["step_id"]).status_code, 200)
        self.assertEqual(self.execute(plan["plan"]["plan_id"], step["step_id"]).status_code, 200)

        def snapshot(client, key):
            headers = {"Authorization": f"Bearer {key}"}
            get = lambda path: client.get(path, headers=headers).json()
            observations = get(f"/v1/connectors/{self.cid}/observations?limit=500")
            native = next(c for c in get("/v1/connections")["items"] if c["name"] == "native")
            return {"native_connection": (native["status"], native["last_event_at"]),
                    "observations": [(i["seq"], i["key"], i["hash"], i["integrity"]) for i in observations["items"]], "obs_integrity": observations["integrity_verified"],
                    "invalidations": get(f"/v1/connectors/{self.cid}/invalidations")["items"],
                    "exchanges": [(e["id"], e["status"], e["fingerprint"], e["new_records"]) for e in get(f"/v1/connectors/{self.cid}/exchanges")["items"]],
                    "evidence": [(e["id"], e["classification"], e["integrity"], e["connector_fingerprint"]) for e in get(f"/v1/intelligence/traces/{tid(1)}/verification-evidence")["items"]],
                    "plan": [(s["step_id"], s["status"], (s.get("result") or {}).get("classification")) for s in get(f"/v1/intelligence/verification-plans/{plan['plan']['plan_id']}")["plan"]["steps"]
                             if s["action"] == "readonly_provider_read"],
                    "binding_valid": [b["valid"] for b in get("/v1/intelligence/bindings")["items"]],
                    "assurance": {k: v for k, v in get(f"/v1/intelligence/traces/{tid(1)}/assurance?binding={binding['id']}").items() if k in
                                  ("independent_outcome", "discrepancy", "authority_current", "verification_evidence_id")},
                    "trace_verified": get(f"/v1/telemetry/traces/{tid(1)}/verify")["integrity_verified"]}

        before = snapshot(self.client, self.admin)
        self.assertEqual(len(before["observations"]), 250)
        self.assertTrue(before["obs_integrity"] and before["trace_verified"] and all(before["binding_valid"]))
        self.assertTrue(any(i["reason"] == "credential_rotated" for i in before["invalidations"]))
        self.assertEqual(before["assurance"]["independent_outcome"], "verified_other_state")

        target = Path(tempfile.mkdtemp()) / "cp.afbk"
        env = {"AGENTFABRIC_BACKUP_KEYS": K1, "AGENTFABRIC_DATABASE_URL": self.database_url, "AGENTFABRIC_ARTIFACT_STORE": self.artifact_store_url}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(cli.main(["backup", "--to", str(target), "--encrypt", "--data-dir", str(self.data_dir)]), 0)
        self.assertNotIn(b"ord_0003", target.read_bytes(), "business identifiers are not visible in the encrypted file")
        fresh = Path(tempfile.mkdtemp())
        (fresh / "runs").mkdir()
        with mock.patch.dict(os.environ, {**env, "AGENTFABRIC_DATABASE_URL": "", "AGENTFABRIC_ARTIFACT_STORE": f"file://{fresh}/store"}):
            self.assertEqual(cli.main(["restore", str(target), "--data-dir", str(fresh)]), 0)
        restored = TestClient(create_app(Settings(data_dir=fresh, artifact_store=f"file://{fresh}/store", secret_keys=self.secret_keys, connector_allow_private=True)),
                              raise_server_exceptions=False)
        self.addCleanup(restored.close)
        after = snapshot(restored, self.admin)
        self.assertEqual(after, before, "every new evidence table survives the restore unchanged, integrity flags included")
        # the restored connector can still decrypt its credential and still holds current authority
        cx = restored.get(f"/v1/connectors/{self.cid}", headers={"Authorization": f"Bearer {self.admin}"}).json()
        self.assertEqual((cx["authority"]["valid_as_verifier"], cx["config_revision"]), (True, before["invalidations"][-1]["to_revision"]))
