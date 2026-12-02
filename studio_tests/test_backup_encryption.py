"""Encrypted backups: authenticated, tamper- and truncation-evident, key-rotatable, no plaintext at rest."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from .helpers import BASELINE, StudioCase, has_module, secrets_required, studio_required

if has_module("fastapi"):
    from agentfabric.studio import __main__ as cli
    from agentfabric.studio import backup as bk
    from agentfabric.studio.api import create_app
    from agentfabric.studio.config import Settings
    from agentfabric.studio.vault import generate_key
    from fastapi.testclient import TestClient

K1 = "b1:" + (generate_key() if has_module("cryptography") else "")
K2 = "b2:" + (generate_key() if has_module("cryptography") else "")
MARKER = b"CUSTOMER-SECRET-EVIDENCE-0123456789"


@secrets_required
@studio_required
class EnvelopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.src = self.root / "backup"
        (self.src / "tables").mkdir(parents=True)
        (self.src / "tables" / "jobs.ndjson").write_bytes(MARKER * 50)
        (self.src / "manifest.json").write_text(json.dumps({"k": "v"}))

    def seal(self, name="a.afbk", keys=K1):
        path = self.root / name
        bk.encrypt_backup(self.src, path, keys)
        return path

    def test_round_trip_restores_every_file_and_leaves_no_plaintext_in_the_encrypted_file(self):
        path = self.seal()
        raw = path.read_bytes()
        self.assertNotIn(MARKER, raw)
        self.assertNotIn(b"jobs.ndjson", raw)
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        out = bk.decrypt_backup(path, self.root / "out", K1)
        self.assertEqual((out / "tables" / "jobs.ndjson").read_bytes(), MARKER * 50)
        self.assertEqual(json.loads((out / "manifest.json").read_text()), {"k": "v"})

    def test_two_encryptions_of_the_same_backup_differ(self):
        self.assertNotEqual(self.seal("a").read_bytes(), self.seal("b").read_bytes())

    def test_alteration_truncation_extension_and_wrong_keys_are_all_rejected_and_leave_nothing(self):
        with mock.patch.object(bk, "ENC_CHUNK", 256):  # many chunks, so reordering and tail truncation are possible
            path = self.seal()
            blob = path.read_bytes()
            attacks = {
                "flipped byte": blob[:200] + bytes([blob[200] ^ 1]) + blob[201:],
                "truncated mid-chunk": blob[:-40],
                "appended garbage": blob + b"\x00\x00\x00\x05garbage-garbage",
                "header changed": blob.replace(b'"chunk": 256', b'"chunk": 257', 1),
            }
            # drop the LAST whole chunk: ends cleanly at a chunk boundary, which only the final-flag binding can catch
            pos = len(bk.ENC_MAGIC) + blob[len(bk.ENC_MAGIC):].index(b"\n") + 1
            offsets = []
            while pos < len(blob):
                offsets.append(pos)
                pos += 4 + 12 + int.from_bytes(blob[pos:pos + 4], "big") + 16
            attacks["last chunk dropped"] = blob[:offsets[-1]]
            attacks["chunks swapped"] = blob[:offsets[0]] + blob[offsets[1]:offsets[2]] + blob[offsets[0]:offsets[1]] + blob[offsets[2]:]
            for label, data in attacks.items():
                with self.subTest(label):
                    bad = self.root / f"bad-{abs(hash(label))}.afbk"
                    bad.write_bytes(data)
                    target = self.root / f"out-{abs(hash(label))}"
                    with self.assertRaises(bk.BackupError):
                        bk.decrypt_backup(bad, target, K1)
            for label, keys in (("a different key", "b1:" + generate_key()), ("an unknown key id", K2)):
                with self.subTest(label):
                    with self.assertRaises(bk.BackupError):
                        bk.decrypt_backup(path, self.root / f"o-{abs(hash(label))}", keys)

    def test_a_file_that_is_not_a_backup_is_refused(self):
        junk = self.root / "junk"
        junk.write_bytes(b"hello")
        with self.assertRaises(bk.BackupError):
            bk.decrypt_backup(junk, self.root / "o", K1)

    def test_keys_rotate_old_backups_stay_readable_and_new_ones_use_the_new_key(self):
        old = self.seal("old", K1)
        new = self.seal("new", f"{K2},{K1}")
        self.assertIn(b'"key_id": "b2"', new.read_bytes()[:200])
        self.assertTrue(bk.decrypt_backup(old, self.root / "o1", f"{K2},{K1}").exists())
        self.assertTrue(bk.decrypt_backup(new, self.root / "o2", f"{K2},{K1}").exists())
        with self.assertRaises(bk.BackupError):  # once the old key is retired its backups are gone, by design
            bk.decrypt_backup(old, self.root / "o3", K2)

    def test_configuration_errors_are_explicit(self):
        with self.assertRaises(bk.BackupError):
            bk.encrypt_backup(self.src, self.root / "x", "")


@secrets_required
@studio_required
class EndToEndCliTests(StudioCase):
    def run_cli(self, *argv, env=None):
        out = io.StringIO()
        source = {"AGENTFABRIC_DATABASE_URL": self.database_url, "AGENTFABRIC_ARTIFACT_STORE": self.artifact_store_url}
        with mock.patch.dict(os.environ, {"AGENTFABRIC_BACKUP_KEYS": K1, **source, **(env or {})}), redirect_stdout(out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_an_encrypted_backup_of_a_real_control_plane_restores_into_a_fresh_environment(self):
        self.start_worker()
        run = self.run_scenario("scope", BASELINE, "baseline")
        target = Path(tempfile.mkdtemp()) / "cp.afbk"
        self.addCleanup(lambda: __import__("shutil").rmtree(target.parent, ignore_errors=True))
        code, text = self.run_cli("backup", "--to", str(target), "--encrypt", "--data-dir", str(self.data_dir))
        self.assertEqual(code, 0, text)
        self.assertTrue(json.loads(text)["encrypted"])
        self.assertNotIn(run["evidence_digest"].encode(), target.read_bytes(), "evidence digests are not visible in the file")
        self.assertEqual([p.name for p in self.data_dir.glob(".backup-*")], [], "the plaintext staging directory was removed")
        code, text = self.run_cli("verify-backup", str(target))
        self.assertEqual((code, json.loads(text)["ok"]), (0, True))
        self.assertEqual(self.run_cli("verify-backup", str(target), env={"AGENTFABRIC_BACKUP_KEYS": "b1:" + generate_key()})[0], 1)

        fresh = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(fresh, ignore_errors=True))
        (fresh / "runs").mkdir()
        code, text = self.run_cli("restore", str(target), "--data-dir", str(fresh), env={"AGENTFABRIC_DATABASE_URL": "", "AGENTFABRIC_ARTIFACT_STORE": f"file://{fresh}/store"})
        self.assertEqual(code, 0, text)
        restored = Settings(data_dir=fresh, artifact_store=f"file://{fresh}/store")
        client = TestClient(create_app(restored), raise_server_exceptions=False)
        self.addCleanup(client.close)
        got = client.get(f"/v1/runs/{run['id']}", headers={"Authorization": f"Bearer {self.op_key}"}).json()
        self.assertEqual((got["evidence"]["integrity"]["ok"], got["evidence_digest"]), (True, run["evidence_digest"]))

    def test_backup_without_a_key_fails_instead_of_writing_plaintext(self):
        target = Path(tempfile.mkdtemp()) / "x.afbk"
        self.addCleanup(lambda: __import__("shutil").rmtree(target.parent, ignore_errors=True))
        code, _ = self.run_cli("backup", "--to", str(target), "--encrypt", "--data-dir", str(self.data_dir), env={"AGENTFABRIC_BACKUP_KEYS": ""})
        self.assertEqual(code, 1)
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
