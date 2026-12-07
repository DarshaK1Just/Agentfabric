"""Migrations 17 and 18 (native telemetry): upgrade from 16 and from the already-deployed 17, backup and restore."""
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

V17_TABLES = {"telemetry_traces", "telemetry_spans", "telemetry_span_sources"}
V18_TABLES = {"telemetry_span_conflicts", "telemetry_incidents", "telemetry_incident_spans"}


def tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


def database_at(version):
    conn = db.connect(Path(tempfile.mkdtemp()) / "cp.db")
    with mock.patch.object(db, "MIGRATIONS", db.MIGRATIONS[:version]):
        db.migrate(conn)
    assert db.schema_version(conn) == version
    return conn


@studio_required
class UpgradeTests(unittest.TestCase):
    def test_migration_17_is_unchanged_so_databases_already_at_17_are_not_rewritten(self):
        self.assertGreaterEqual(len(db.MIGRATIONS), 18)
        sql = db.MIGRATIONS[16]
        for table in V17_TABLES:
            self.assertIn(f"CREATE TABLE {table}(", sql)
        self.assertNotIn("conflict", sql)
        self.assertNotIn("ingest_seq", sql)

    def test_16_to_latest_adds_exactly_the_new_tables_and_keeps_rows(self):
        conn = database_at(16)
        self.assertFalse((V17_TABLES | V18_TABLES) & tables(conn))
        conn.execute("INSERT INTO workspaces(id,name,created_at) VALUES ('ws_keep','keep','2026-01-01T00:00:00Z')")
        conn.commit()
        before = tables(conn)
        latest = len(db.MIGRATIONS)
        fresh = database_at(latest)
        expected = tables(fresh) - before  # every table a fresh latest database has beyond schema 16
        fresh.close()
        self.assertTrue((V17_TABLES | V18_TABLES) <= expected)
        self.assertEqual(db.migrate(conn), latest)
        self.assertEqual(tables(conn) - before, expected)
        self.assertEqual(conn.execute("SELECT name FROM workspaces WHERE id='ws_keep'").fetchone()[0], "keep")
        self.assertEqual(db.migrate(conn), latest)
        conn.close()

    def test_existing_17_database_with_spans_is_backfilled_deterministically(self):
        conn = database_at(17)
        conn.execute("INSERT INTO workspaces(id,name,created_at) VALUES ('ws_a','a','2026-01-01T00:00:00Z')")
        conn.execute("INSERT INTO telemetry_traces(workspace_id,trace_id,schema_version,span_count,created_at,updated_at) "
                     "VALUES ('ws_a','t1',1,3,'x','x'),('ws_a','t2',1,1,'x','x')")
        rows = [("t1", "bb", "2026-01-01T00:00:02Z"), ("t1", "aa", "2026-01-01T00:00:02Z"),
                ("t1", "cc", "2026-01-01T00:00:01Z"), ("t2", "aa", "2026-01-01T00:00:09Z")]
        for trace, span_id, received in rows:
            conn.execute("INSERT INTO telemetry_spans(workspace_id,trace_id,span_id,record_json,record_hash,received_at) "
                         "VALUES ('ws_a',?,?,'{}','h',?)", (trace, span_id, received))
        conn.commit()
        self.assertEqual(db.migrate(conn), len(db.MIGRATIONS))
        got = conn.execute("SELECT trace_id,span_id,ingest_seq FROM telemetry_spans ORDER BY trace_id,ingest_seq").fetchall()
        self.assertEqual([tuple(r) for r in got], [("t1", "cc", 1), ("t1", "aa", 2), ("t1", "bb", 3), ("t2", "aa", 1)])
        marks = {r[0]: r[1] for r in conn.execute("SELECT trace_id,ingest_seq FROM telemetry_traces").fetchall()}
        self.assertEqual(marks, {"t1": 3, "t2": 1}, "the watermark equals the number of backfilled spans")
        conn.close()

    def test_a_17_binary_refuses_an_18_database(self):
        conn = database_at(18)
        with mock.patch.object(db, "MIGRATIONS", db.MIGRATIONS[:17]):
            with self.assertRaises(RuntimeError):
                db.migrate(conn)
        conn.close()


@studio_required
class BackupRestoreTests(StudioCase):
    def test_observations_provenance_conflicts_and_incidents_survive_backup_and_restore(self):
        token = self.post("/v1/connections", {"kind": "python_sdk", "name": "native"}).json()["ingest_token"]
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        send = lambda d: self.client.post("/v1/otlp/v1/traces", content=json.dumps(d).encode(), headers=headers)
        self.assertEqual(send(envelope(trace="9" * 32)).status_code, 200)
        self.assertEqual(send(envelope(trace="9" * 32, service="other")).headers["X-AgentFabric-Conflicting-Spans"], "1")
        failing = envelope(trace="9" * 32, span="d" * 16, service="payments")
        failing["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["status"] = {"code": 2, "message": "declined"}
        self.assertEqual(send(failing).status_code, 200)
        before = self.get("/v1/telemetry/traces/" + "9" * 32).json()
        incidents_before = self.get("/v1/telemetry/incidents").json()
        self.assertEqual(len(incidents_before["incidents"]), 1)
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
        auth = {"Authorization": f"Bearer {self.op_key}"}
        after = client.get("/v1/telemetry/traces/" + "9" * 32, headers=auth).json()
        self.assertTrue(after["integrity_verified"])
        self.assertEqual((after["conflicting_offers"], after["watermark"]), (1, before["watermark"]))
        self.assertEqual([s["span_id"] for s in after["spans"]], [s["span_id"] for s in before["spans"]])
        self.assertEqual([s["source_exports"] for s in after["spans"]], [s["source_exports"] for s in before["spans"]])
        self.assertEqual(client.get("/v1/telemetry/incidents", headers=auth).json(), incidents_before)
