"""AF-A01 / AF-A06 (as understood; the original independent reproducers were not available to me): stored telemetry
commitments are RECOMPUTED from the stored canonical payload and immutable metadata, never trusted from a stored hash column,
and event retries are idempotent only when they are exact."""
import unittest

from .helpers import StudioCase, has_module, studio_required

if has_module("fastapi"):
    from agentfabric.studio import ingest
    from agentfabric.studio.util import sha256_json


@studio_required
class TelemetryCase(StudioCase):
    def setUp(self):
        super().setUp()
        self.token = self.post("/v1/connections", {"kind": "python_sdk", "name": "sdk"}).json()["ingest_token"]
        self.dbx = self.db()  # one connection for direct tampering; the pool is bounded on purpose

    def ev(self, n, kind="tool_call", payload=None, execution="exec-1", **kw):
        base = {"execution_id": execution, "event_id": f"{execution}:{n}", "kind": kind, "agent": "bot", "revision": "v1",
                "occurred_at": f"2026-12-01T10:00:0{n}.000Z", "payload": payload or {}}
        base.update(kw)
        return base

    def send(self, *events, expect=200):
        r = self.post("/v1/ingest/events", {"events": list(events)}, key=self.token)
        self.assertEqual(r.status_code, expect, r.text)
        return r

    def standard(self, execution="exec-1"):
        self.send(self.ev(1, "execution_started", execution=execution), self.ev(2, payload={"tool": "issue_refund", "args": {"a": 1}}, execution=execution),
                  self.ev(3, "execution_finished", {"status": "succeeded"}, execution=execution))
        return self.execution(execution)

    def execution(self, external="exec-1"):
        return next(i for i in self.get("/v1/external-executions").json()["items"] if i["external_id"] == external)

    def verify(self, execution_id):
        return ingest.verify_execution(self.dbx, execution_id)

    def problems(self, execution_id):
        return self.verify(execution_id)["problems"]


class RecomputedCommitmentTests(TelemetryCase):
    def test_a_clean_execution_verifies_and_reports_its_commitment_version(self):
        ex = self.standard()
        self.assertEqual((ex["chain_verified"], ex["commitment_version"], ex["integrity_problems"]), (True, 2, []))

    def test_altering_a_stored_payload_is_detected_even_though_the_stored_hash_column_still_matches(self):
        ex = self.standard()
        self.dbx.execute("UPDATE external_events SET payload_json=? WHERE execution_id=? AND seq=2",
                          ('{"args": {"a": 999999}, "tool": "issue_refund"}', ex["id"]))
        self.assertIn("payload_does_not_match_commitment", self.problems(ex["id"]))
        self.assertFalse(self.execution()["chain_verified"])

    def test_every_immutable_metadata_field_is_committed(self):
        for sql, label in (
            ("UPDATE external_events SET occurred_at='2026-12-01T09:00:00.000Z' WHERE execution_id=? AND seq=2", "event time"),
            ("UPDATE external_events SET redacted=1 WHERE execution_id=? AND seq=2", "redaction flag"),
            ("UPDATE external_events SET kind='tool_result' WHERE execution_id=? AND seq=2", "kind"),
            ("UPDATE external_events SET event_id='forged:2' WHERE execution_id=? AND seq=2", "event id"),
        ):
            with self.subTest(label):
                self.dbx.execute("DELETE FROM external_events")
                self.dbx.execute("DELETE FROM external_executions")
                ex = self.standard(execution=f"exec-{abs(hash(label)) % 9999}")
                self.assertTrue(self.verify(ex["id"])["ok"])
                self.dbx.execute(sql, (ex["id"],))
                self.assertFalse(self.verify(ex["id"])["ok"], label)

    def test_the_executions_identity_is_committed_agent_revision_connection_and_external_id(self):
        for column, value in (("agent", "other-bot"), ("revision", "v2-forged"), ("external_id", "renamed")):
            with self.subTest(column):
                self.dbx.execute("DELETE FROM external_events")
                self.dbx.execute("DELETE FROM external_executions")
                ex = self.standard(execution=f"exec-{column}")
                self.dbx.execute(f"UPDATE external_executions SET {column}=? WHERE id=?", (value, ex["id"]))
                self.assertFalse(self.verify(ex["id"])["ok"], column)

    def test_lateness_is_committed_so_an_after_the_fact_event_cannot_be_promoted_to_on_time(self):
        self.standard()
        self.send(self.ev(4, payload={"tool": "late_tool"}))  # arrives after execution_finished: kept, flagged late
        ex = self.execution()
        self.assertEqual(ex["late_events"], 1)
        self.assertTrue(self.verify(ex["id"])["ok"])
        self.dbx.execute("UPDATE external_events SET late=0 WHERE execution_id=? AND seq=4", (ex["id"],))
        self.assertFalse(self.verify(ex["id"])["ok"])

    def test_sequence_count_head_and_projections_are_validated(self):
        ex = self.standard()
        db = self.dbx
        cases = {
            "sequence_gap": ("DELETE FROM external_events WHERE execution_id=? AND seq=2", None),
            "event_count_mismatch": ("UPDATE external_executions SET event_count=7 WHERE id=?", None),
            "head_mismatch": ("UPDATE external_executions SET head_hash=? WHERE id=?", "f" * 64),
            "status_projection_mismatch": ("UPDATE external_executions SET status='failed' WHERE id=?", None),
            "started_at_projection_mismatch": ("UPDATE external_executions SET started_at='2020-01-01T00:00:00.000Z' WHERE id=?", None),
        }
        for expected, (sql, extra) in cases.items():
            with self.subTest(expected):
                db.execute("DELETE FROM external_events")
                db.execute("DELETE FROM external_executions")
                ex = self.standard(execution=f"exec-{expected}")
                db.execute(sql, (extra, ex["id"]) if extra else (ex["id"],))
                self.assertIn(expected, self.problems(ex["id"]))

    def test_truncating_the_tail_is_detected(self):
        ex = self.standard()
        self.dbx.execute("DELETE FROM external_events WHERE execution_id=? AND seq=3", (ex["id"],))
        found = self.problems(ex["id"])
        self.assertTrue({"event_count_mismatch", "head_mismatch"} & set(found), found)

    def test_a_tampered_execution_can_never_pass_a_contract(self):
        contract = self.post("/v1/contracts", {"name": "c", "spec": {"contract_version": 1, "assertions": [
            {"id": "tried", "type": "tool_called", "tool": "issue_refund", "min": 1}]}}).json()
        ex = self.standard()
        ok = self.post(f"/v1/contracts/{contract['id']}/evaluations", {"execution_id": ex["id"]}).json()
        self.assertEqual(ok["verdict"], "pass")
        self.dbx.execute("UPDATE external_events SET payload_json=? WHERE execution_id=? AND seq=2",
                          ('{"args": {}, "tool": "issue_refund", "x": 1}', ex["id"]))
        bad = self.post(f"/v1/contracts/{contract['id']}/evaluations", {"execution_id": ex["id"]}).json()
        self.assertEqual(bad["verdict"], "inconclusive")
        self.assertTrue(all(a["status"] == "unknown" for a in bad["result"]["assertions"]), bad["result"])
        self.assertFalse(bad["result"]["evidence"]["chain_ok"])


class LegacyEvidenceTests(TelemetryCase):
    def test_version_1_evidence_is_reported_legacy_and_is_never_trusted(self):
        """Rows written under the old commitment cannot bind their metadata. They stay readable, but are not upgraded."""
        db = self.dbx
        conn_id = db.execute("SELECT id FROM connections").fetchone()[0]
        db.execute("INSERT INTO external_executions(id,workspace_id,connection_id,external_id,agent,revision,status,started_at,updated_at,"
                   "event_count,head_hash,commitment_version) VALUES ('ext_legacy',?,?,'old','bot','v1','succeeded',"
                   "'2026-11-01T10:00:01.000Z','2026-11-01T10:00:01.000Z',1,?,1)", (self.workspace, conn_id, "x" * 64))
        payload_hash = sha256_json({"kind": "execution_finished", "payload": {"status": "succeeded"}})
        digest = ingest._event_hash("ext_legacy", 1, "old:1", "execution_finished", payload_hash, ingest.ZERO)
        db.execute("UPDATE external_executions SET head_hash=? WHERE id='ext_legacy'", (digest,))
        db.execute("INSERT INTO external_events(execution_id,seq,event_id,kind,payload_json,payload_hash,redacted,occurred_at,received_at,"
                   "prev_hash,hash,commitment_version,late) VALUES ('ext_legacy',1,'old:1','execution_finished',?,?,0,"
                   "'2026-11-01T10:00:01.000Z','2026-11-01T10:00:01.000Z',?,?,1,0)",
                   ('{"status": "succeeded"}', payload_hash, ingest.ZERO, digest))
        result = ingest.verify_execution(db, "ext_legacy")
        self.assertFalse(result["ok"])
        self.assertEqual(result["problems"], ["legacy_commitment"], "internally consistent, but metadata is unbound: not trusted")
        view = next(i for i in self.get("/v1/external-executions").json()["items"] if i["external_id"] == "old")
        self.assertEqual((view["chain_verified"], view["commitment_version"]), (False, 1))


class RetryAndConflictTests(TelemetryCase):
    def test_an_exact_retry_is_a_duplicate_and_changes_nothing(self):
        self.send(self.ev(1, "execution_started"))
        before = self.execution()
        again = self.send(self.ev(1, "execution_started")).json()
        self.assertEqual((again["accepted"], again["duplicates"]), (0, 1))
        self.assertEqual(self.execution()["head_hash"], before["head_hash"])

    def test_the_same_event_id_with_different_immutable_content_is_rejected(self):
        self.send(self.ev(1, "execution_started"), self.ev(2, payload={"tool": "a"}))
        before = self.execution()
        for label, event in (("payload", self.ev(2, payload={"tool": "b"})),
                             ("time", self.ev(2, payload={"tool": "a"}, occurred_at="2026-12-01T11:11:11.000Z")),
                             ("kind", self.ev(2, "tool_result", payload={"tool": "a"}))):
            r = self.post("/v1/ingest/events", {"events": [event]}, key=self.token)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "event_conflict"), label)
        self.assertEqual(self.execution()["head_hash"], before["head_hash"])
        self.assertTrue(self.execution()["chain_verified"])

    def test_an_event_cannot_contradict_the_executions_recorded_agent_or_revision(self):
        self.send(self.ev(1, "execution_started"))
        for label, event in (("agent", self.ev(2, agent="impostor")), ("revision", self.ev(2, revision="v-other"))):
            r = self.post("/v1/ingest/events", {"events": [event]}, key=self.token)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "execution_metadata_conflict"), label)
        self.send({k: v for k, v in self.ev(2).items() if k not in ("agent", "revision")})  # omitting them is fine
        self.assertTrue(self.execution()["chain_verified"])

    def test_a_conflicting_batch_is_atomic(self):
        self.send(self.ev(1, "execution_started"))
        r = self.post("/v1/ingest/events", {"events": [self.ev(2), self.ev(1, "execution_started", occurred_at="2026-12-01T12:00:00.000Z")]},
                      key=self.token)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.execution()["event_count"], 1, "the valid event in the same batch must not have been applied")

    def test_the_servers_lateness_marker_cannot_be_forged_by_a_client(self):
        self.send(self.ev(1, "execution_started"))
        r = self.post("/v1/ingest/events", {"events": [self.ev(2, payload={"late": True})]}, key=self.token)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "reserved_key"))


if __name__ == "__main__":
    unittest.main()
