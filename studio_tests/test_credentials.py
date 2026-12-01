"""Credential lifecycle: rotation with an optional grace window, immediate revocation, and what is never exposed."""
import unittest

from .helpers import StudioCase

NOW = "2026-12-01T10:00:01.000Z"


class CredentialTests(StudioCase):
    def make(self, name="sdk"):
        r = self.post("/v1/connections", {"kind": "python_sdk", "name": name})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def ingest(self, token, n):
        ev = {"execution_id": f"e{n}", "event_id": f"e{n}:1", "kind": "execution_started", "occurred_at": NOW, "agent": "a", "payload": {}}
        return self.post("/v1/ingest/events", {"events": [ev]}, key=token).status_code

    def rotate(self, connection, grace=0, key=None):
        return self.post(f"/v1/connections/{connection['id']}/rotate-key", {"grace_seconds": grace}, key=key)

    def test_rotation_without_grace_kills_the_old_key_and_shows_the_new_one_once(self):
        conn = self.make()
        old = conn["ingest_token"]
        self.assertEqual(self.ingest(old, 1), 200)
        rotated = self.rotate(conn)
        self.assertEqual(rotated.status_code, 201, rotated.text)
        new = rotated.json()["ingest_token"]
        self.assertNotEqual(new, old)
        self.assertEqual(self.ingest(old, 2), 401)
        self.assertEqual(self.ingest(new, 3), 200)
        listed = self.get("/v1/connections").json()["items"][0]
        self.assertNotIn("ingest_token", listed)
        self.assertNotIn(new.split(".")[1], str(listed))
        self.assertEqual(listed["ingest_key"]["state"], "active")
        # events from before and after the rotation belong to the same connection
        items = self.get("/v1/external-executions").json()["items"]
        self.assertEqual(len(items), 2)

    def test_grace_window_lets_both_keys_work_until_it_ends(self):
        conn = self.make()
        old = conn["ingest_token"]
        new = self.rotate(conn, grace=600).json()["ingest_token"]
        self.assertEqual((self.ingest(old, 1), self.ingest(new, 2)), (200, 200))
        view = self.get("/v1/connections").json()["items"][0]["ingest_key"]
        self.assertIsNotNone(view["previous_key_expires_at"])
        self.conn.execute("UPDATE api_keys SET expires_at='2020-01-01T00:00:00.000Z' WHERE connection_id=? AND revoked_at IS NULL AND expires_at IS NOT NULL", (conn["id"],))
        self.assertEqual((self.ingest(old, 3), self.ingest(new, 4)), (401, 200))
        self.assertIsNone(self.get("/v1/connections").json()["items"][0]["ingest_key"]["previous_key_expires_at"])

    def test_rotating_twice_in_a_grace_window_retires_the_oldest_key(self):
        conn = self.make()
        first = conn["ingest_token"]
        second = self.rotate(conn, grace=600).json()["ingest_token"]
        third = self.rotate(conn, grace=600).json()["ingest_token"]
        self.assertEqual((self.ingest(first, 1), self.ingest(second, 2), self.ingest(third, 3)), (401, 200, 200))

    def test_revocation_is_immediate_total_and_idempotent(self):
        conn = self.make()
        old = conn["ingest_token"]
        new = self.rotate(conn, grace=600).json()["ingest_token"]
        for _ in range(2):
            r = self.client.delete(f"/v1/connections/{conn['id']}/ingest-key", headers=self.hdr(idem=False))
            self.assertEqual(r.status_code, 204)
        self.assertEqual((self.ingest(old, 1), self.ingest(new, 2)), (401, 401))
        self.assertEqual(self.get("/v1/connections").json()["items"][0]["ingest_key"]["state"], "revoked")
        verify = self.post(f"/v1/connections/{conn['id']}/verify").json()
        self.assertEqual(verify["status"], "failed")
        # a revoked connection can be recovered by rotating, which issues a fresh working key
        again = self.rotate(conn).json()["ingest_token"]
        self.assertEqual(self.ingest(again, 3), 200)
        self.assertEqual(self.get("/v1/connections").json()["items"][0]["ingest_key"]["state"], "active")

    def test_permissions_isolation_and_audit(self):
        conn = self.make()
        self.assertEqual(self.rotate(conn, key=self.viewer_key).status_code, 403)
        self.assertEqual(self.client.delete(f"/v1/connections/{conn['id']}/ingest-key", headers=self.hdr(self.viewer_key, idem=False)).status_code, 403)
        _, other, _ = self.make_workspace("other")
        self.assertEqual(self.rotate(conn, key=other).status_code, 404)
        self.assertEqual(self.post(f"/v1/connections/{conn['id']}/rotate-key", {"grace_seconds": 999999}).status_code, 422)
        native = self.post("/v1/connections", {"kind": "native_runtime", "name": "native"}).json()
        self.assertEqual(self.rotate(native).status_code, 404)
        token = self.rotate(conn, grace=60).json()["ingest_token"]
        actions = [r["action"] for r in self.conn.execute("SELECT action, detail_json FROM audit_log")]
        self.assertIn("ingest_key.rotate", actions)
        dump = str([tuple(r) for r in self.conn.execute("SELECT * FROM audit_log")])
        self.assertNotIn(token.split(".")[1], dump)


if __name__ == "__main__":
    unittest.main()
