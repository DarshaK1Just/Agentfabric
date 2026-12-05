"""Real PostgreSQL concurrency checks for the native observation transaction."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from unittest import mock

from .helpers import CANDIDATE, StudioCase
from .test_connectors import manifest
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

    def test_unrelated_trace_commits_while_another_observation_is_held_open(self):
        from agentfabric.studio import telemetry

        slow_trace, fast_trace = "a" * 32, "b" * 32
        self.assertEqual(self.send(envelope(trace="c" * 32, span="c" * 16)).status_code, 200)
        entered, release = threading.Event(), threading.Event()
        original = telemetry._observe_incident

        def delay(conn, workspace, record, now, counted):
            if record["trace_id"] == slow_trace:
                entered.set()
                if not release.wait(5):
                    raise AssertionError("controlled observation hold timed out")
            return original(conn, workspace, record, now, counted)

        with mock.patch.object(telemetry, "_observe_incident", side_effect=delay):
            with ThreadPoolExecutor(max_workers=2) as executor:
                slow = executor.submit(self.send, envelope(trace=slow_trace, span="a" * 16))
                try:
                    self.assertTrue(entered.wait(2))
                    fast = executor.submit(self.send, envelope(trace=fast_trace, span="b" * 16))
                    try:
                        fast_response = fast.result(timeout=2)
                    except FutureTimeout:
                        self.fail("unrelated observation blocked on the held transaction")
                    self.assertEqual(fast_response.status_code, 200, fast_response.text)
                finally:
                    release.set()
                self.assertEqual(slow.result(timeout=5).status_code, 200)
        for trace in (slow_trace, fast_trace):
            verified = self.get(f"/v1/telemetry/traces/{trace}/verify")
            self.assertEqual(verified.status_code, 200, verified.text)
            self.assertTrue(verified.json()["integrity_verified"])

    def test_reversed_multi_trace_exports_do_not_deadlock(self):
        a, b = "d" * 32, "e" * 32
        first = envelope(trace=a, span="1" * 16)
        first["resourceSpans"].extend(envelope(trace=b, span="2" * 16)["resourceSpans"])
        second = envelope(trace=b, span="3" * 16)
        second["resourceSpans"].extend(envelope(trace=a, span="4" * 16)["resourceSpans"])
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(self.send, doc) for doc in (first, second)]
            responses = [future.result(timeout=5) for future in futures]
        self.assertTrue(all(r.status_code == 200 for r in responses), [r.text for r in responses])
        self.assertEqual(sum(int(r.headers["X-AgentFabric-Accepted-Spans"]) for r in responses), 4)
        for trace in (a, b):
            detail = self.get(f"/v1/telemetry/traces/{trace}").json()
            self.assertEqual((detail["watermark"], detail["integrity_verified"]), (2, True))

    def test_observation_projection_catalog_and_authoritative_admission_overlap(self):
        def ingest(index):
            return self.send(envelope(trace=f"{index + 1000:032x}", span=f"{index + 1000:016x}", service="worker"))

        def catalog():
            return self.post("/v1/connectors/catalog/import", {"entries": [manifest()]})

        def admission():
            return self.post("/v1/jobs/scenario-runs", {"scenario_id": "refund", "revision": CANDIDATE,
                                                        "role": "candidate"})

        with ThreadPoolExecutor(max_workers=8) as executor:
            ingests = [executor.submit(ingest, i) for i in range(20)]
            connector = executor.submit(catalog)
            job = executor.submit(admission)
            projection = executor.submit(lambda: self.post("/v1/intelligence/project"))
            responses = [future.result(timeout=15) for future in ingests]
            connector_response, job_response, projection_response = (future.result(timeout=15) for future in
                                                                     (connector, job, projection))
        self.assertTrue(all(r.status_code == 200 for r in responses), [r.text for r in responses if r.status_code != 200])
        self.assertEqual(connector_response.status_code, 200, connector_response.text)
        self.assertEqual(job_response.status_code, 202, job_response.text)
        self.assertEqual(projection_response.status_code, 200, projection_response.text)
        final = self.post("/v1/intelligence/project")
        self.assertEqual(final.status_code, 200, final.text)
        self.assertTrue(final.json()["complete"])
        graph = self.get("/v1/intelligence/graph").json()
        worker = next(entity for entity in graph["entities"] if entity["kind"] == "service" and entity["name"] == "worker")
        self.assertEqual(worker["spans"], 20)
        self.assertEqual(self.get("/v1/connectors/counts").json()["discoverable"], 1)
        self.assertEqual(self.get(f"/v1/jobs/{job_response.json()['id']}").status_code, 200)
