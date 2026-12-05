"""Real PostgreSQL concurrency checks for the native observation transaction."""

import json
from concurrent.futures import ThreadPoolExecutor

from .helpers import StudioCase
from .test_native_telemetry import envelope
from .test_postgres import postgres_required


@postgres_required
class ObservationConcurrencyTests(StudioCase):
    force_postgres = True

    def setUp(self):
        super().setUp()
        self.token = self.post("/v1/connections", {"kind": "python_sdk", "name": "concurrent-native"}).json()["ingest_token"]

    def send(self, doc):
        return self.client.post("/v1/otlp/v1/traces", content=json.dumps(doc).encode(),
                                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})

    def test_distinct_traces_share_no_connection_row_and_incident_cap_holds(self):
        def export(index):
            doc = envelope(trace=f"{index + 1:032x}", span=f"{index + 1:016x}", service="payments")
            span = doc["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
            span["status"] = {"code": 2, "message": "ProviderTimeout"}
            return self.send(doc)

        with ThreadPoolExecutor(max_workers=8) as executor:
            responses = list(executor.map(export, range(60)))
        self.assertTrue(all(r.status_code == 200 for r in responses), [r.text for r in responses if r.status_code != 200])
        self.assertEqual(sum(int(r.headers["X-AgentFabric-Accepted-Spans"]) for r in responses), 60)
        row = self.conn.execute("SELECT id,status,last_event_at FROM connections WHERE name='concurrent-native'").fetchone()
        self.assertEqual((row["status"], row["last_event_at"]), ("receiving", None))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM telemetry_connection_activity WHERE connection_id=?",
                                           (row["id"],)).fetchone()[0], 60)
        incidents = self.get("/v1/telemetry/incidents").json()["incidents"]
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["occurrence_count"], 60)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM telemetry_incident_spans WHERE incident_id=?",
                                           (incidents[0]["id"],)).fetchone()[0], 50)
        view = next(x for x in self.get("/v1/connections").json()["items"] if x["id"] == row["id"])
        self.assertEqual(view["status"], "receiving")
        self.assertIsNotNone(view["last_event_at"])

    def test_same_trace_concurrent_exports_keep_gap_free_watermark(self):
        trace = "e" * 32

        def export(index):
            return self.send(envelope(trace=trace, span=f"{index + 1:016x}"))

        with ThreadPoolExecutor(max_workers=8) as executor:
            responses = list(executor.map(export, range(24)))
        self.assertTrue(all(r.status_code == 200 for r in responses), [r.text for r in responses if r.status_code != 200])
        self.assertEqual(sum(int(r.headers["X-AgentFabric-Accepted-Spans"]) for r in responses), 24)
        rows = self.conn.execute("SELECT ingest_seq FROM telemetry_spans WHERE trace_id=? ORDER BY ingest_seq",
                                 (trace,)).fetchall()
        self.assertEqual([r[0] for r in rows], list(range(1, 25)))
        detail = self.get(f"/v1/telemetry/traces/{trace}").json()
        self.assertEqual((detail["watermark"], len(detail["spans"]), detail["integrity_verified"]), (24, 24, True))
