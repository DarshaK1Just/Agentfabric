"""Migration 17 (native telemetry): upgrade from 16 keeps data, backup/restore keeps observations and conflicts."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from .helpers import StudioCase, has_module, studio_required
from .test_backup_encryption import K1
from .test_native_telemetry import envelope

if has_module("fastapi"):
    from agentfabric.studio import __main__ as cli
    from agentfabric.studio import db
    from agentfabric.studio.api import create_app
    from agentfabric.studio.config import Settings
    from fastapi.testclient import TestClient

TELEMETRY_TABLES = {"telemetry_traces", "telemetry_spans", "telemetry_span_sources", "telemetry_span_conflicts"}


def tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


@studio_required
class UpgradeFrom16Tests(unittest.TestCase):
    def test_upgrade_adds_only_new_tables_and_keeps_existing_rows(self):
        path = Path(tempfile.mkdtemp()) / "cp.db"
        conn = db.connect(path)
        with mock.patch.object(db, "MIGRATIONS", db.MIGRATIONS[:16]):
            db.migrate(conn)
        self.assertEqual(db.schema_version(conn), 16)
        self.assertFalse(TELEMETRY_TABLES & tables(conn))
        conn.execute("INSERT INTO workspaces(id,name,created_at) VALUES ('ws_keep','keep','2026-01-01T00:00:00Z')")
        conn.commit()
        before = tables(conn)
        self.assertEqual(db.migrate(conn), 17)
        self.assertEqual(tables(conn) - before, TELEMETRY_TABLES)
        self.assertEqual(conn.execute("SELECT name FROM workspaces WHERE id='ws_keep'").fetchone()[0], "keep")
        self.assertEqual(db.migrate(conn), 17, "re-running is a no-op")
        conn.close()

    def test_a_pre_17_binary_refuses_a_17_database_instead_of_running_on_it(self):
        path = Path(tempfile.mkdtemp()) / "cp.db"
        conn = db.connect(path)
        db.migrate(conn)
        with mock.patch.object(db, "MIGRATIONS", db.MIGRATIONS[:16]):
            with self.assertRaises(RuntimeError):
                db.migrate(conn)
        conn.close()


@studio_required
class BackupRestoreTests(StudioCase):
    def test_observations_provenance_and_conflicts_survive_backup_and_restore(self):
        token = self.post("/v1/connections", {"kind": "python_sdk", "name": "native"}).json()["ingest_token"]
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        doc = envelope(trace="9" * 32)
        self.assertEqual(self.client.post("/v1/otlp/v1/traces", content=json.dumps(doc).encode(), headers=headers).status_code, 200)
        forged = envelope(trace="9" * 32, service="other")
        self.assertEqual(self.client.post("/v1/otlp/v1/traces", content=json.dumps(forged).encode(), headers=headers)
                         .headers["X-AgentFabric-Conflicting-Spans"], "1")
        before = self.get("/v1/telemetry/traces/" + "9" * 32).json()
        target = Path(tempfile.mkdtemp()) / "cp.afbk"
        env = {"AGENTFABRIC_BACKUP_KEYS": K1, "AGENTFABRIC_DATABASE_URL": self.database_url,
               "AGENTFABRIC_ARTIFACT_STORE": self.artifact_store_url}
        with mock.patch.dict("os.environ", env):
            self.assertEqual(cli.main(["backup", "--to", str(target), "--encrypt", "--data-dir", str(self.data_dir)]), 0)
        fresh = Path(tempfile.mkdtemp())
        (fresh / "runs").mkdir()
        with mock.patch.dict("os.environ", {**env, "AGENTFABRIC_DATABASE_URL": "",
                                            "AGENTFABRIC_ARTIFACT_STORE": f"file://{fresh}/store"}):
            self.assertEqual(cli.main(["restore", str(target), "--data-dir", str(fresh)]), 0)
        client = TestClient(create_app(Settings(data_dir=fresh, artifact_store=f"file://{fresh}/store")),
                            raise_server_exceptions=False)
        self.addCleanup(client.close)
        after = client.get("/v1/telemetry/traces/" + "9" * 32, headers={"Authorization": f"Bearer {self.op_key}"}).json()
        self.assertTrue(after["integrity_verified"])
        self.assertEqual(after["conflicting_offers"], 1)
        self.assertEqual([s["span_id"] for s in after["spans"]], [s["span_id"] for s in before["spans"]])
        self.assertEqual([s["source_exports"] for s in after["spans"]], [s["source_exports"] for s in before["spans"]])
