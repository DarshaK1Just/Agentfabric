"""M2: sealed run bundles, portable artifact storage, multi-environment access, corruption, crash recovery, backup/restore."""
import hashlib
import io
import json
import os
import signal
import socket
import tarfile
import tempfile
import subprocess
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest import mock

from .helpers import BASELINE, CANDIDATE, ROOT, StudioCase, has_module, requires, studio_required

BASE_URL = os.environ.get("AGENTFABRIC_TEST_DATABASE_URL", "")
postgres_required = requires(lambda: bool(BASE_URL) and has_module("psycopg"),
                             "set AGENTFABRIC_TEST_DATABASE_URL and install requirements-postgres.lock")
s3_required = requires(lambda: has_module("moto") and has_module("boto3"),
                       "install requirements-s3.lock and requirements-s3-test.lock")

if has_module("fastapi"):
    from agentfabric.studio import artifacts as art
    from agentfabric.studio import backup as bk
    from agentfabric.studio.api import create_app
    from agentfabric.studio.config import Settings
    from agentfabric.studio.db import connect, migrate
    from fastapi.testclient import TestClient


def make_run_dir(parent, name="run", files=None):
    d = Path(parent) / name
    d.mkdir(parents=True)
    for rel, data in (files or {"journal.db": b"J" * 100, "payments.db": b"P" * 50, "calls.log": b"c\n"}).items():
        (d / rel).write_bytes(data)
    return d


@studio_required
class BundleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_the_same_files_always_have_the_same_identity(self):
        a = make_run_dir(self.root, "a")
        b = make_run_dir(self.root, "b")
        os.utime(b / "calls.log", (12345, 12345))  # different mtimes must not change the identity
        (self.root / "s").mkdir()
        pa, sha_a, _, _ = art.pack(a, self.root / "s")
        pb, sha_b, _, _ = art.pack(b, self.root / "s")
        self.assertEqual(sha_a, sha_b)
        (b / "calls.log").write_bytes(b"different\n")
        self.assertNotEqual(art.pack(b, self.root / "s")[1], sha_a)

    def test_unpack_round_trips_and_checks_every_file_against_the_manifest(self):
        src = make_run_dir(self.root)
        (self.root / "s").mkdir()
        path, sha, _, manifest = art.pack(src, self.root / "s")
        out = self.root / "out"
        out.mkdir()
        got = art.unpack(path, out)
        self.assertEqual(got, manifest)
        self.assertEqual((out / "journal.db").read_bytes(), b"J" * 100)

    def hostile(self, build):
        path = self.root / f"h-{uuid.uuid4().hex}.tar"
        with tarfile.open(path, "w") as tar:
            build(tar)
        out = self.root / f"o-{uuid.uuid4().hex}"
        out.mkdir()
        return path, out

    def add(self, tar, name, data=b"x", **kw):
        info = tarfile.TarInfo(name)
        info.size = len(data)
        for k, v in kw.items():
            setattr(info, k, v)
        tar.addfile(info, io.BytesIO(data))

    def test_hostile_bundles_are_refused(self):
        def traversal(tar):
            self.add(tar, "MANIFEST.json", b'{"files":[]}')
            self.add(tar, "files/../../escape")

        def symlink(tar):
            info = tarfile.TarInfo("files/link")
            info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(info)

        def absolute(tar):
            self.add(tar, "/etc/cron.d/x")

        def stray(tar):
            self.add(tar, "MANIFEST.json", b'{"files":[]}')
            self.add(tar, "other/file")
        for build in (traversal, symlink, absolute, stray):
            path, out = self.hostile(build)
            with self.assertRaises(art.ArtifactUnsafe):
                art.unpack(path, out)
        self.assertEqual(list((self.root).glob("escape*")), [])

    def test_a_bundle_whose_files_do_not_match_its_manifest_is_corrupt(self):
        def liar(tar):
            body = json.dumps({"files": [{"path": "a", "size": 1, "sha256": "0" * 64}]}).encode()
            self.add(tar, "MANIFEST.json", body)
            self.add(tar, "files/a", b"x")
        path, out = self.hostile(liar)
        with self.assertRaises(art.ArtifactCorrupt):
            art.unpack(path, out)

        def extra(tar):
            self.add(tar, "MANIFEST.json", json.dumps({"files": []}).encode())
            self.add(tar, "files/unlisted", b"x")
        path, out = self.hostile(extra)
        with self.assertRaises(art.ArtifactCorrupt):
            art.unpack(path, out)

    def test_oversized_bundles_are_refused(self):
        with mock.patch.object(art, "MAX_BYTES", 10):
            path, out = self.hostile(lambda t: (self.add(t, "MANIFEST.json", b'{"files":[]}'), self.add(t, "files/a", b"x" * 50)))
            with self.assertRaises(art.ArtifactUnsafe):
                art.unpack(path, out)


class StoreContract:
    """The behaviour every store must have. Subclasses provide ``make_store`` and ``corrupt``."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = Path(self.tmp.name) / "obj"
        self.src.write_bytes(b"sealed run bytes" * 100)
        self.sha = hashlib.sha256(self.src.read_bytes()).hexdigest()
        self.store = self.make_store()

    def test_publish_is_idempotent_and_readable(self):
        self.assertTrue(self.store.put("ws_a", self.src, self.sha))
        self.assertFalse(self.store.put("ws_a", self.src, self.sha))  # duplicate / lost response retried: a no-op
        out = Path(self.tmp.name) / "out"
        self.store.get_to("ws_a", self.sha, out)
        self.assertEqual(out.read_bytes(), self.src.read_bytes())
        self.assertEqual(list(self.store.list()), [("ws_a", self.sha)])

    def test_objects_are_tenant_scoped(self):
        self.store.put("ws_a", self.src, self.sha)
        self.assertFalse(self.store.exists("ws_b", self.sha))
        with self.assertRaises(art.ArtifactMissing):
            self.store.get_to("ws_b", self.sha, Path(self.tmp.name) / "stolen")

    def test_a_missing_object_is_reported_as_missing(self):
        with self.assertRaises(art.ArtifactMissing):
            self.store.get_to("ws_a", "ab" * 32, Path(self.tmp.name) / "x")

    def test_a_corrupted_object_is_detected_on_read(self):
        self.store.put("ws_a", self.src, self.sha)
        self.corrupt("ws_a", self.sha)
        with self.assertRaises(art.ArtifactCorrupt):
            self.store.get_to("ws_a", self.sha, Path(self.tmp.name) / "x")

    def test_hostile_identifiers_are_rejected(self):
        for ws, sha in (("../x", self.sha), ("ws/a", self.sha), (".hidden", self.sha), ("ws_a", "../../etc/passwd"), ("ws_a", "AB" * 32)):
            with self.assertRaises(ValueError):
                self.store.exists(ws, sha)


@studio_required
class LocalStoreTests(StoreContract, unittest.TestCase):
    def make_store(self):
        return art.LocalStore(Path(self.tmp.name) / "store")

    def corrupt(self, ws, sha):
        path = self.store._path(ws, sha)
        data = bytearray(path.read_bytes())
        data[10] ^= 0xFF
        path.write_bytes(bytes(data))

    def test_a_crash_mid_upload_never_exposes_a_partial_object(self):
        final = self.store._path("ws_a", self.sha)
        final.parent.mkdir(parents=True)
        (final.parent / ".tmp-deadbeef").write_bytes(b"half an upl")  # what a killed writer leaves behind
        self.assertFalse(self.store.exists("ws_a", self.sha))
        self.assertEqual(list(self.store.list()), [])
        self.assertTrue(self.store.put("ws_a", self.src, self.sha))  # and a retry succeeds
        self.assertEqual(list(self.store.list()), [("ws_a", self.sha)])

    def test_bytes_that_change_while_publishing_are_not_published(self):
        with self.assertRaises(art.ArtifactCorrupt):
            self.store.put("ws_a", self.src, "00" * 32)  # claimed identity does not match the bytes
        self.assertFalse(self.store.exists("ws_a", "00" * 32))
        self.assertEqual([p.name for p in (self.store.root / "ws_a" / "sha256").iterdir()], [])


@studio_required
@s3_required
class S3StoreTests(StoreContract, unittest.TestCase):
    """The same contract against a real S3 protocol server (moto's HTTP server), through boto3."""

    def make_store(self):
        from moto.server import ThreadedMotoServer
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.server = ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
        self.server.start()
        self.addCleanup(self.server.stop)
        env = mock.patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "us-east-1"})
        env.start()
        self.addCleanup(env.stop)
        self.endpoint = f"http://127.0.0.1:{port}"
        import boto3
        self.bucket = "bundles-" + uuid.uuid4().hex[:12]  # moto keeps state process-wide: one bucket per test
        boto3.client("s3", endpoint_url=self.endpoint).create_bucket(Bucket=self.bucket)
        return art.S3Store(self.bucket, "af", endpoint_url=self.endpoint)

    def corrupt(self, ws, sha):
        self.store.client.put_object(Bucket=self.bucket, Key=self.store._key(ws, sha), Body=b"tampered bytes")


# ---------------------------------------------------------------------------------------------- integration
class SharedStoreCase(StudioCase):
    """A control plane on PostgreSQL with an artifact store that two isolated environments both reach."""
    force_postgres = True
    lease_seconds = 3.0

    def make_artifact_store(self):
        self.store_dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.store_dir, ignore_errors=True))
        return "file://" + self.store_dir

    def environment_b(self):
        """A second API environment: its own data directory, nothing shared with A except the database and the store."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = Settings(data_dir=Path(tmp.name), database_url=self.database_url, artifact_store=self.artifact_store_url,
                            runner="disabled", max_active_jobs=500)
        client = TestClient(create_app(settings), raise_server_exceptions=False)
        self.addCleanup(client.close)
        return settings, client

    def get_on(self, client, path):
        return client.get(path, headers={"Authorization": f"Bearer {self.op_key}"})

    def run_on_a(self, scenario="refund", revision=BASELINE, role="baseline"):
        return self.run_scenario(scenario, revision, role)


@postgres_required
class TwoEnvironmentTests(SharedStoreCase):
    def test_an_environment_with_no_local_files_serves_a_run_it_never_executed(self):
        self.start_worker()
        run = self.run_on_a()
        settings_b, client_b = self.environment_b()
        self.assertFalse((settings_b.runs_dir / self.workspace / run["id"]).exists(), "B must start with nothing")
        self.assertNotEqual(settings_b.data_dir, self.data_dir)

        detail_b = self.get_on(client_b, f"/v1/runs/{run['id']}").json()
        self.assertEqual(detail_b["evidence"]["integrity"], {"ok": True, "problems": []})
        self.assertEqual(detail_b["evidence_digest"], run["evidence_digest"])
        self.assertTrue(detail_b["ledger"], "the provider ledger came from the sealed bundle")
        self.assertEqual(detail_b["ledger"], run["ledger"])
        self.assertEqual(self.get_on(client_b, f"/v1/runs/{run['id']}/events").status_code, 200)
        self.assertEqual(self.get_on(client_b, f"/v1/runs/{run['id']}/uncertain-effects").status_code, 200)
        self.assertTrue((settings_b.runs_dir / self.workspace / run["id"]).exists(), "materialised from the store, not shared")
        replay = client_b.post(f"/v1/runs/{run['id']}/replay-verify", headers={"Authorization": f"Bearer {self.op_key}",
                                                                              "Idempotency-Key": uuid.uuid4().hex})
        self.assertEqual(replay.status_code, 200, replay.text)

    def test_a_corrupted_object_is_never_served_as_evidence(self):
        self.start_worker()
        run = self.run_on_a()
        sha = self.db().execute("SELECT bundle_sha256 FROM runs WHERE id=?", (run["id"],)).fetchone()[0]
        obj = Path(self.store_dir) / self.workspace / "sha256" / sha
        data = bytearray(obj.read_bytes())
        data[len(data) // 2] ^= 0x01
        obj.write_bytes(bytes(data))
        settings_b, client_b = self.environment_b()
        response = self.get_on(client_b, f"/v1/runs/{run['id']}/events")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "artifact_corrupt"))
        detail = self.get_on(client_b, f"/v1/runs/{run['id']}").json()
        self.assertFalse(detail["evidence"]["integrity"]["ok"])
        self.assertIn("artifact_corrupt", detail["evidence"]["integrity"]["problems"])
        self.assertFalse(detail["trusted"])
        self.assertFalse((settings_b.runs_dir / self.workspace / run["id"]).exists(), "corrupt bytes were never materialised")

    def test_a_missing_object_is_unavailable_not_passing(self):
        self.start_worker()
        run = self.run_on_a()
        sha = self.db().execute("SELECT bundle_sha256 FROM runs WHERE id=?", (run["id"],)).fetchone()[0]
        (Path(self.store_dir) / self.workspace / "sha256" / sha).unlink()
        _, client_b = self.environment_b()
        response = self.get_on(client_b, f"/v1/runs/{run['id']}/events")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (503, "artifact_missing"))
        detail = self.get_on(client_b, f"/v1/runs/{run['id']}").json()
        self.assertIn("artifact_missing", detail["evidence"]["integrity"]["problems"])
        self.assertFalse(detail["trusted"])

    def test_one_workspaces_object_is_not_reachable_through_another_workspace(self):
        self.start_worker()
        run = self.run_on_a()
        sha = self.db().execute("SELECT bundle_sha256 FROM runs WHERE id=?", (run["id"],)).fetchone()[0]
        other, other_op, _ = self.make_workspace("other")
        store = art.open_store(self.settings)
        self.assertFalse(store.exists(other, sha))
        with self.assertRaises(art.ArtifactMissing):
            store.get_to(other, sha, Path(self.data_dir) / "stolen")
        self.assertEqual(self.client.get(f"/v1/runs/{run['id']}", headers={"Authorization": f"Bearer {other_op}"}).status_code, 404)


@postgres_required
class CrashRecoveryTests(SharedStoreCase):
    lease_seconds = 2.0

    def submit_refund(self):
        r = self.post("/v1/jobs/scenario-runs", {"scenario_id": "refund", "revision": CANDIDATE, "role": "candidate"})
        self.assertEqual(r.status_code, 202, r.text)
        return r.json()["id"]

    def wait_exit(self, proc, timeout=40):
        deadline = time.time() + timeout
        while proc.poll() is None and time.time() < deadline:
            time.sleep(0.1)
        self.assertIsNotNone(proc.poll(), "the worker did not reach the failpoint")

    def refund_count(self, run_dir):
        import sqlite3
        with closing(sqlite3.connect(run_dir / "payments.db")) as db:
            return db.execute("SELECT COUNT(*) FROM effects WHERE operation='refund'").fetchone()[0]

    def test_a_worker_killed_between_publishing_and_registering_recovers_on_the_same_host(self):
        job_id = self.submit_refund()
        crashed = self.start_worker(AGENTFABRIC_FAILPOINT="after_seal_before_register")
        self.wait_exit(crashed)
        self.assertEqual(crashed.returncode, 137)
        db = self.db()
        row = db.execute("SELECT bundle_sha256, completed_at FROM runs").fetchone()
        self.assertEqual((row[0], row[1]), (None, None), "nothing may be registered before the transaction")
        store = art.open_store(self.settings)
        self.assertEqual(len(list(store.list())), 1, "the published object is an orphan")

        self.start_worker()  # the same host (same data directory) restarts: the lease lapses and the run resumes
        job = self.wait_job(job_id, 60)
        self.assertEqual(job["status"], "succeeded", job)
        run = self.get(f"/v1/runs/{job['result']['run_id']}").json()
        self.assertEqual(run["evidence"]["integrity"], {"ok": True, "problems": []})
        run_dir = self.data_dir / "runs" / self.workspace / run["id"]
        self.assertEqual(self.refund_count(run_dir), 1, "provider-side evidence: exactly one refund, never two")
        registered = {(r[0], r[1]) for r in db.execute("SELECT workspace_id,bundle_sha256 FROM runs WHERE bundle_sha256 IS NOT NULL")}
        self.assertEqual(len(registered), 1)
        self.assertIn(next(iter(registered)), set(store.list()))

    def test_a_retry_on_a_host_without_the_unsealed_state_refuses_instead_of_repeating_the_effect(self):
        job_id = self.submit_refund()
        crashed = self.start_worker(AGENTFABRIC_FAILPOINT="after_seal_before_register")
        self.wait_exit(crashed)
        run_dir_a = self.data_dir / "runs" / self.workspace
        effects_before = [self.refund_count(p) for p in run_dir_a.iterdir()]
        self.assertEqual(effects_before, [1])

        other_host = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(other_host, ignore_errors=True))
        self.start_worker(data_dir=other_host)  # shares only the database and the artifact store
        job = self.wait_job(job_id, 60)
        self.assertEqual((job["status"], job["error_code"]), ("failed", "RunStateUnavailable"))
        self.assertEqual([self.refund_count(p) for p in run_dir_a.iterdir()], [1])
        self.assertEqual(list((Path(other_host) / "runs").rglob("payments.db")), [], "the second host executed nothing")
        run = self.db().execute("SELECT execution_status, bundle_sha256 FROM runs").fetchone()
        self.assertEqual((run[0], run[1]), ("abandoned", None))


# ---------------------------------------------------------------------------------------------- backup / restore
@postgres_required
class BackupRestoreTests(SharedStoreCase):
    def seed(self):
        self.start_worker()
        runs = [self.run_on_a("refund", BASELINE, "baseline"), self.run_on_a("scope", CANDIDATE, "candidate")]
        created = self.post("/v1/connections", {"kind": "python_sdk", "name": "bk"}).json()
        events = [{"execution_id": "exec-bk", "event_id": f"exec-bk:{n}", "kind": kind, "occurred_at": "2026-12-01T10:00:00Z",
                   "agent": "bot", "payload": {}} for n, kind in ((1, "execution_started"), (2, "tool_call"), (3, "execution_finished"))]
        self.assertEqual(self.post("/v1/ingest/events", {"events": events}, key=created["ingest_token"]).status_code, 200)
        return runs

    def fresh_target(self, engine):
        """An empty control plane + empty store on the chosen engine, nothing shared with the source."""
        data = tempfile.mkdtemp()
        store = tempfile.mkdtemp()
        self.addCleanup(lambda: [__import__("shutil").rmtree(p, ignore_errors=True) for p in (data, store)])
        url = ""
        if engine == "postgres":
            from .test_postgres import create_schema, drop_schema, schema_url
            schema = "t_" + uuid.uuid4().hex[:16]
            create_schema(schema)
            self.addCleanup(drop_schema, schema)
            url = schema_url(schema)
        settings = Settings(data_dir=Path(data), database_url=url, artifact_store="file://" + store, runner="disabled")
        (Path(data) / "runs").mkdir(parents=True, exist_ok=True)
        return settings

    def test_a_full_backup_restores_into_a_fresh_environment_and_serves_verified_evidence(self):
        runs = self.seed()
        with closing(connect(self.settings.control_db, settings=self.settings)) as conn:
            backup_dir = Path(tempfile.mkdtemp()) / "bk"
            made = bk.create_backup(conn, self.settings, backup_dir)
        self.addCleanup(lambda: __import__("shutil").rmtree(backup_dir.parent, ignore_errors=True))
        self.assertEqual(made["artifacts"], 2)
        self.assertEqual(bk.verify_backup(backup_dir), [])

        for engine in ("postgres", "sqlite"):  # same backup restores into either engine
            target = self.fresh_target(engine)
            started = time.monotonic()
            report = bk.restore_backup(backup_dir, target)
            elapsed = time.monotonic() - started
            self.assertEqual(report["rows"], made["rows"])
            self.assertLess(elapsed, 30, "recovery of this dataset must be fast; recorded in the milestone report")
            client = TestClient(create_app(target), raise_server_exceptions=False)
            self.addCleanup(client.close)
            for run in runs:
                got = self.get_on(client, f"/v1/runs/{run['id']}").json()
                self.assertEqual(got["evidence"]["integrity"], {"ok": True, "problems": []}, engine)
                self.assertEqual(got["evidence_digest"], run["evidence_digest"])
                self.assertEqual(got["ledger"], run["ledger"])
            chain = self.get_on(client, "/v1/external-executions").json()
            self.assertTrue(any(i["external_id"] == "exec-bk" for i in chain["items"]))
            with self.assertRaises(bk.BackupError):  # restoring over existing data is refused
                bk.restore_backup(backup_dir, target)

    def test_a_tampered_backup_is_rejected_before_anything_is_restored(self):
        self.seed()
        with closing(connect(self.settings.control_db, settings=self.settings)) as conn:
            backup_dir = Path(tempfile.mkdtemp()) / "bk"
            bk.create_backup(conn, self.settings, backup_dir)
        self.addCleanup(lambda: __import__("shutil").rmtree(backup_dir.parent, ignore_errors=True))
        victim = next((backup_dir / "artifacts").rglob("*"))
        while victim.is_dir():
            victim = next(victim.iterdir())
        data = bytearray(victim.read_bytes())
        data[len(data) // 2] ^= 0xFF
        victim.write_bytes(bytes(data))
        self.assertTrue(any("corrupt" in p for p in bk.verify_backup(backup_dir)))

        table = backup_dir / "tables" / "jobs.ndjson"
        table.write_text(table.read_text().replace("succeeded", "failed_", 1))
        self.assertTrue(any("jobs" in p for p in bk.verify_backup(backup_dir)))

        target = self.fresh_target("sqlite")
        with self.assertRaises(bk.BackupError):
            bk.restore_backup(backup_dir, target)
        with closing(connect(target.control_db, settings=target)) as conn:
            migrate(conn)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0, "a refused restore leaves the target empty")
        self.assertEqual(list(art.open_store(target).list()), [])

    def test_an_incomplete_backup_is_not_usable(self):
        self.seed()
        with closing(connect(self.settings.control_db, settings=self.settings)) as conn:
            backup_dir = Path(tempfile.mkdtemp()) / "bk"
            bk.create_backup(conn, self.settings, backup_dir)
        self.addCleanup(lambda: __import__("shutil").rmtree(backup_dir.parent, ignore_errors=True))
        (backup_dir / "manifest.json").unlink()  # the marker of completeness, written last
        with self.assertRaises(bk.BackupError):
            bk.verify_backup(backup_dir)

    def test_a_backup_fails_loudly_when_a_referenced_bundle_is_gone(self):
        self.seed()
        sha = self.db().execute("SELECT bundle_sha256 FROM runs WHERE bundle_sha256 IS NOT NULL LIMIT 1").fetchone()[0]
        (Path(self.store_dir) / self.workspace / "sha256" / sha).unlink()
        with closing(connect(self.settings.control_db, settings=self.settings)) as conn:
            with self.assertRaises(bk.BackupError):
                bk.create_backup(conn, self.settings, Path(tempfile.mkdtemp()) / "bk")

    def test_runs_that_predate_bundles_can_be_sealed_and_then_served_elsewhere(self):
        self.start_worker()
        run = self.run_on_a()
        db = self.db()
        db.execute("UPDATE runs SET bundle_sha256=NULL, bundle_size=NULL, bundle_manifest_json=NULL WHERE id=?", (run["id"],))
        for p in (Path(self.store_dir)).rglob("*"):
            if p.is_file():
                p.unlink()
        with closing(connect(self.settings.control_db, settings=self.settings)) as conn:
            self.assertEqual(bk.seal_legacy_runs(conn, self.settings), {"sealed": 1, "skipped_no_files": 0})
        _, client_b = self.environment_b()
        self.assertEqual(self.get_on(client_b, f"/v1/runs/{run['id']}").json()["evidence"]["integrity"]["ok"], True)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------------------------- real S3 protocol (MinIO)
def _minio_available():
    import shutil
    if os.environ.get("AGENTFABRIC_TEST_MINIO") != "1" or not shutil.which("docker") or not has_module("boto3"):
        return False
    return subprocess.run(["docker", "image", "inspect", "minio/minio:latest"], capture_output=True).returncode == 0


class MinioServer:
    """A disposable MinIO container on a loopback port with throwaway credentials. Nothing outside it is touched."""

    def start(self):
        self.name = "afminio-" + uuid.uuid4().hex[:8]
        self.user, self.password = "afminio", uuid.uuid4().hex
        subprocess.run(["docker", "run", "-d", "--rm", "--name", self.name, "-p", "127.0.0.1::9000", "-e", f"MINIO_ROOT_USER={self.user}",
                        "-e", f"MINIO_ROOT_PASSWORD={self.password}", "minio/minio:latest", "server", "/data"],
                       check=True, capture_output=True)
        port = subprocess.run(["docker", "port", self.name, "9000/tcp"], capture_output=True, text=True, check=True).stdout.split(":")[-1].strip()
        self.endpoint = f"http://127.0.0.1:{port}"
        import urllib.request
        for _ in range(100):
            try:
                urllib.request.urlopen(self.endpoint + "/minio/health/live", timeout=1)
                return self
            except Exception:
                time.sleep(0.2)
        self.stop()
        raise RuntimeError("MinIO did not become ready")

    def stop(self):
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)

    def client(self):
        import boto3
        return boto3.client("s3", endpoint_url=self.endpoint, aws_access_key_id=self.user, aws_secret_access_key=self.password,
                            region_name="us-east-1")


@studio_required
@requires(_minio_available, "set AGENTFABRIC_TEST_MINIO=1 (needs Docker, the minio/minio image and boto3)")
class MinioStoreTests(StoreContract, unittest.TestCase):
    """The same store contract against a REAL S3-compatible server (MinIO), which, unlike moto, enforces PUT checksums."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = MinioServer().start()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def make_store(self):
        self.bucket = "bundles-" + uuid.uuid4().hex[:10]
        self.server.client().create_bucket(Bucket=self.bucket)
        env = mock.patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": self.server.user, "AWS_SECRET_ACCESS_KEY": self.server.password,
                                           "AWS_DEFAULT_REGION": "us-east-1"})
        env.start()
        self.addCleanup(env.stop)
        return art.S3Store(self.bucket, "af", endpoint_url=self.server.endpoint)

    def corrupt(self, ws, sha):
        self.store.client.put_object(Bucket=self.bucket, Key=self.store._key(ws, sha), Body=b"tampered bytes")

    def test_the_service_itself_rejects_bytes_that_do_not_match_the_declared_checksum(self):
        import base64
        from botocore.exceptions import ClientError
        wrong = base64.b64encode(hashlib.sha256(b"something else").digest()).decode()
        with self.assertRaises(ClientError) as caught:
            self.store.client.put_object(Bucket=self.bucket, Key="af/probe", Body=b"payload", ChecksumSHA256=wrong)
        self.assertIn(caught.exception.response["Error"]["Code"], ("BadDigest", "InvalidRequest", "XAmzContentSHA256Mismatch", "XAmzContentChecksumMismatch"))


@postgres_required
@requires(_minio_available, "set AGENTFABRIC_TEST_MINIO=1 (needs Docker, the minio/minio image and boto3)")
class MinioTwoEnvironmentTests(SharedStoreCase):
    """Two isolated environments (own data directories, no shared files) sharing only PostgreSQL and a REAL S3-compatible bucket."""

    def setUp(self):
        self.minio = MinioServer().start()
        self.addCleanup(self.minio.stop)
        self.bucket = "af-" + uuid.uuid4().hex[:10]
        self.minio.client().create_bucket(Bucket=self.bucket)
        env = mock.patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": self.minio.user, "AWS_SECRET_ACCESS_KEY": self.minio.password,
                                           "AWS_DEFAULT_REGION": "us-east-1", "AGENTFABRIC_S3_ENDPOINT_URL": self.minio.endpoint})
        env.start()
        self.addCleanup(env.stop)
        super().setUp()

    def make_artifact_store(self):
        return f"s3://{self.bucket}/agentfabric"

    def test_a_run_executed_in_one_environment_is_served_and_verified_by_another_through_a_real_bucket(self):
        self.start_worker()
        run = self.run_on_a()
        objects = [o["Key"] for o in self.minio.client().list_objects_v2(Bucket=self.bucket).get("Contents", [])]
        self.assertEqual(len(objects), 1)
        self.assertTrue(objects[0].startswith(f"agentfabric/{self.workspace}/sha256/"))
        settings_b, client_b = self.environment_b()
        self.assertFalse((settings_b.runs_dir / self.workspace / run["id"]).exists())
        response = self.get_on(client_b, f"/v1/runs/{run['id']}")
        self.assertEqual(response.status_code, 200, response.text)
        detail = response.json()
        self.assertEqual(detail["evidence"]["integrity"], {"ok": True, "problems": []})
        self.assertEqual(detail["ledger"], run["ledger"])
        # corrupt the object in the real bucket: environment B refuses it
        key = objects[0]
        self.minio.client().put_object(Bucket=self.bucket, Key=key, Body=b"tampered")
        import shutil
        shutil.rmtree(settings_b.runs_dir / self.workspace / run["id"])
        response = self.get_on(client_b, f"/v1/runs/{run['id']}/events")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "artifact_corrupt"))
