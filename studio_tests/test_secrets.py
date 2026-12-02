"""M3c: encrypted per-workspace secrets, scoped permission, key rotation, tenant isolation of credentials."""
import tempfile
import unittest
from pathlib import Path

from .helpers import StudioCase, has_module, secrets_required, studio_required

if has_module("fastapi"):
    from agentfabric.studio import vault as V
    from agentfabric.studio.api import create_app
    from agentfabric.studio.auth import create_key
    from agentfabric.studio.config import Settings
    from fastapi.testclient import TestClient

TEST_KEY = "sk_test_AAAABBBBCCCCDDDD1234"
LIVE_KEY = "sk_live_AAAABBBBCCCCDDDD1234"
K1, K2 = "k1:" + V.generate_key() if has_module("cryptography") else "", "k2:" + V.generate_key() if has_module("cryptography") else ""


@secrets_required
@studio_required
class VaultUnitTests(unittest.TestCase):
    def test_round_trip_and_binding_to_workspace_name_and_key(self):
        vault = V.Vault(V.parse_keys(K1))
        key_id, blob = vault.encrypt("ws_a", "stripe_test_key", TEST_KEY)
        self.assertNotIn(TEST_KEY, blob)
        self.assertEqual(vault.decrypt("ws_a", "stripe_test_key", key_id, blob), TEST_KEY)
        for ws, name, kid in (("ws_b", "stripe_test_key", "k1"), ("ws_a", "other", "k1"), ("ws_a", "stripe_test_key", "k9")):
            with self.assertRaises(V.SecretUnreadable):
                vault.decrypt(ws, name, kid, blob)

    def test_two_encryptions_of_the_same_value_differ(self):
        vault = V.Vault(V.parse_keys(K1))
        self.assertNotEqual(vault.encrypt("w", "n", "same")[1], vault.encrypt("w", "n", "same")[1])

    def test_key_configuration_is_validated(self):
        for bad in ("nokey", "k1:short", "K1:" + V.generate_key(), f"{K1},{K1}", "k1:!!!!"):
            with self.assertRaises(V.VaultError):
                V.parse_keys(bad)
        self.assertEqual([k for k, _ in V.parse_keys(f"{K1},{K2}")], ["k1", "k2"])


class DoubleProviders:
    """The app's Stripe provider points at a loopback double: storing a credential makes ONE account-identity call to the provider,
    and the tests must never send even a fake credential to the real api.stripe.com."""

    def build_providers(self):
        from agentfabric.studio.provider_adapters import StripeTestProvider
        from .test_contracts import StripeDouble
        self.double = StripeDouble()
        self.addCleanup(self.double.close)
        self.double.valid_keys |= {TEST_KEY, "sk_test_ZZZZYYYYXXXX9876"}
        return {"stripe": StripeTestProvider(None, self.double.url)}


@secrets_required
@studio_required
class SecretApiTests(DoubleProviders, StudioCase):
    secret_keys = K1

    def setUp(self):
        super().setUp()
        _, self.admin = create_key(self.conn, self.workspace, "operator", "secrets-admin", permissions=["secrets"])

    def put(self, value=TEST_KEY, key=None, ws_name="stripe_test_key", kind="stripe_test_key"):
        return self.client.put(f"/v1/secrets/{ws_name}", json={"kind": kind, "value": value},
                               headers={"Authorization": f"Bearer {key or self.admin}"})

    def stripe_state(self, key=None):
        items = self.get("/v1/providers", key=key).json()["items"]
        return next(i for i in items if i["name"] == "stripe")["state"]

    def test_writing_needs_the_scoped_permission_and_is_audited_when_refused(self):
        denied = self.put(key=self.op_key)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(self.put(key=self.viewer_key).status_code, 403)
        audited = self.db().execute("SELECT COUNT(*) FROM audit_log WHERE action='secret.put' AND outcome='denied'").fetchone()[0]
        self.assertEqual(audited, 1)
        self.assertEqual(self.put().status_code, 200)

    def test_the_value_is_never_returned_stored_in_clear_or_written_to_the_audit_log(self):
        response = self.put()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json()), {"name", "kind", "account_id", "account_verified", "key_id", "created_at", "updated_at"})
        self.assertNotIn(TEST_KEY, response.text)
        listing = self.get("/v1/secrets")
        self.assertNotIn(TEST_KEY, listing.text)
        self.assertEqual([i["name"] for i in listing.json()["items"]], ["stripe_test_key"])
        db = self.db()
        row = db.execute("SELECT ciphertext, key_id FROM workspace_secrets").fetchone()
        self.assertNotIn(TEST_KEY, row[0])
        self.assertEqual(row[1], "k1")
        self.assertNotIn(TEST_KEY, " ".join(str(tuple(r)) for r in db.execute("SELECT * FROM audit_log").fetchall()))
        if not self.database_url:  # raw bytes of the SQLite files (database and write-ahead log) never contain the plaintext
            raw = b"".join(p.read_bytes() for p in Path(self.data_dir).glob("studio.db*"))
            self.assertNotIn(TEST_KEY.encode(), raw)

    def test_live_keys_and_wrong_names_are_refused(self):
        self.assertEqual(self.put(LIVE_KEY).status_code, 422)
        self.assertEqual(self.put(LIVE_KEY).json()["error"]["code"], "live_key_refused")
        self.assertEqual(self.put(ws_name="other").status_code, 422)
        self.assertEqual(self.get("/v1/secrets").json()["items"], [])

    def test_the_workspaces_own_key_is_what_the_provider_uses_and_neighbours_get_none(self):
        other, other_op, _ = self.make_workspace("neighbour")
        _, other_admin = create_key(self.conn, other, "operator", "admin", permissions=["secrets"])
        self.assertEqual(self.stripe_state(), "blocked")
        self.put()
        self.assertEqual(self.stripe_state(), "ready")
        self.assertEqual(self.stripe_state(key=other_op), "blocked", "another workspace must not inherit this key")
        self.assertEqual(self.get("/v1/secrets", key=other_op).json()["items"], [])
        self.assertEqual(self.client.delete("/v1/secrets/stripe_test_key", headers={"Authorization": f"Bearer {other_admin}"}).status_code, 404)
        self.assertEqual(self.stripe_state(), "ready", "the other workspace's delete attempt changed nothing")
        self.assertEqual(self.client.delete("/v1/secrets/stripe_test_key", headers={"Authorization": f"Bearer {self.admin}"}).status_code, 204)
        self.assertEqual(self.stripe_state(), "blocked")

    def test_a_ciphertext_copied_to_another_workspace_or_tampered_with_does_not_decrypt(self):
        other, other_op, _ = self.make_workspace("neighbour")
        self.put()
        db = self.db()
        row = db.execute("SELECT * FROM workspace_secrets").fetchone()
        db.execute("INSERT INTO workspace_secrets(id,workspace_id,name,kind,key_id,ciphertext,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                   ("sec_stolen", other, row["name"], row["kind"], row["key_id"], row["ciphertext"], row["created_at"], row["updated_at"]))
        self.assertEqual(self.stripe_state(key=other_op), "blocked", "a row copied across workspaces must fail authentication")
        blob = bytearray(__import__("base64").b64decode(row["ciphertext"]))
        blob[-1] ^= 1
        db.execute("UPDATE workspace_secrets SET ciphertext=? WHERE id=?", (__import__("base64").b64encode(bytes(blob)).decode(), row["id"]))
        self.assertEqual(self.stripe_state(), "blocked", "a tampered ciphertext must not decrypt")

    def test_updating_a_secret_replaces_it_and_reuses_the_row(self):
        self.put()
        self.put("sk_test_ZZZZYYYYXXXX9876")
        self.assertEqual(len(self.get("/v1/secrets").json()["items"]), 1)
        self.assertEqual(self.stripe_state(), "ready")


@secrets_required
@studio_required
class SecretWithoutKeysTests(StudioCase):
    def test_secret_storage_reports_itself_unconfigured_instead_of_storing_in_clear(self):
        _, admin = create_key(self.conn, self.workspace, "operator", "a", permissions=["secrets"])
        r = self.client.put("/v1/secrets/stripe_test_key", json={"kind": "stripe_test_key", "value": TEST_KEY},
                            headers={"Authorization": f"Bearer {admin}"})
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (503, "secrets_unconfigured"))
        self.assertFalse(self.get("/v1/secrets").json()["configured"])
        self.assertEqual(self.db().execute("SELECT COUNT(*) FROM workspace_secrets").fetchone()[0], 0)

    def test_malformed_master_keys_stop_the_server_from_starting(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError):
                create_app(Settings(data_dir=Path(tmp), secret_keys="k1:not-a-key"))


@secrets_required
@studio_required
class MasterKeyRotationTests(DoubleProviders, StudioCase):
    secret_keys = f"{K1}"

    def app_with(self, keys):
        settings = Settings(**{**self.settings.__dict__, "secret_keys": keys})
        client = TestClient(create_app(settings), raise_server_exceptions=False)
        self.addCleanup(client.close)
        return settings, client

    def state(self, client):
        items = client.get("/v1/providers", headers={"Authorization": f"Bearer {self.op_key}"}).json()["items"]
        return next(i for i in items if i["name"] == "stripe")["state"]

    def test_rotating_the_master_key_re_encrypts_every_secret_and_the_old_key_can_then_be_retired(self):
        from agentfabric.studio.auth import create_key as mk
        _, admin = mk(self.conn, self.workspace, "operator", "a", permissions=["secrets"])
        self.assertEqual(self.client.put("/v1/secrets/stripe_test_key", json={"kind": "stripe_test_key", "value": TEST_KEY},
                                         headers={"Authorization": f"Bearer {admin}"}).status_code, 200)
        db = self.db()
        before = db.execute("SELECT key_id, ciphertext FROM workspace_secrets").fetchone()
        self.assertEqual(before[0], "k1")

        both = f"{K2},{K1}"  # step 1: the new key goes FIRST; the old stays readable
        settings, client = self.app_with(both)
        self.assertEqual(self.state(client), "ready", "secrets encrypted under the old key still work")
        result = V.rotate_all(db, V.Vault(V.parse_keys(both)))
        self.assertEqual(result, {"rotated": 1, "unreadable": []})
        after = db.execute("SELECT key_id, ciphertext FROM workspace_secrets").fetchone()
        self.assertEqual(after[0], "k2")
        self.assertNotEqual(after[1], before[1])

        _, only_new = self.app_with(K2)  # step 3: the old key is retired
        self.assertEqual(self.state(only_new), "ready")
        _, only_old = self.app_with(K1)
        self.assertEqual(self.state(only_old), "blocked", "the retired key can no longer read the rotated secret")

    def test_rotation_reports_secrets_it_cannot_read_instead_of_destroying_them(self):
        from agentfabric.studio.auth import create_key as mk
        _, admin = mk(self.conn, self.workspace, "operator", "a", permissions=["secrets"])
        self.client.put("/v1/secrets/stripe_test_key", json={"kind": "stripe_test_key", "value": TEST_KEY},
                        headers={"Authorization": f"Bearer {admin}"})
        db = self.db()
        original = db.execute("SELECT ciphertext FROM workspace_secrets").fetchone()[0]
        result = V.rotate_all(db, V.Vault(V.parse_keys(K2)))  # k1 was dropped too early
        self.assertEqual(result["rotated"], 0)
        self.assertEqual(len(result["unreadable"]), 1)
        self.assertEqual(db.execute("SELECT ciphertext FROM workspace_secrets").fetchone()[0], original)


if __name__ == "__main__":
    unittest.main()
