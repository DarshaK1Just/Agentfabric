"""SDK behaviour against a real server process: batching, outage recovery, bounded loss, redaction."""

import os
import socket
import subprocess
import sys
import time
import unittest

from .helpers import HAVE_STUDIO, ROOT, StudioCase

if HAVE_STUDIO:
    from agentfabric.sdk import StudioClient, StudioError


@unittest.skipUnless(HAVE_STUDIO, "install the 'studio' extra to run Studio tests")
class SdkTests(StudioCase):
    def setUp(self):
        super().setUp()
        self.token = self.post("/v1/connections", {"kind": "python_sdk", "name": "sdk"}).json()["ingest_token"]
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = None
        self.addCleanup(self.stop_server)

    def start_server(self):
        self.server = subprocess.Popen(
            [sys.executable, "-m", "agentfabric.studio", "serve", "--port", str(self.port), "--data-dir", str(self.data_dir)],
            cwd=ROOT, env=dict(os.environ, PYTHONPATH=str(ROOT)), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        self.fail("server did not start")

    def stop_server(self):
        if self.server and self.server.poll() is None:
            self.server.terminate()
            self.server.wait(10)

    def executions(self):
        return {e["external_id"]: e for e in self.get("/v1/external-executions").json()["items"]}

    def test_buffered_client_batches_events_without_loss(self):
        self.start_server()
        client = StudioClient(self.url, self.token, buffered=True, batch_size=25, flush_interval=0.1)
        for run in range(4):
            with client.execution(f"run-{run}", agent="batcher") as execution:
                for step in range(20):
                    execution.tool_call(f"tool-{step}")
        self.assertTrue(client.close())
        stats = client.stats()
        self.assertEqual((stats["pending"], stats["dropped"]), (0, 0))
        found = self.executions()
        self.assertEqual(len(found), 4)
        self.assertTrue(all(e["event_count"] == 22 and e["status"] == "succeeded" and e["chain_verified"]
                            for e in found.values()))  # start + 20 calls + finish

    def test_an_outage_is_survived_without_duplicates_or_exceptions(self):
        client = StudioClient(self.url, self.token, buffered=True, retries=0, flush_interval=0.1, batch_size=10)
        with client.execution("outage", agent="resilient") as execution:  # nothing is listening yet
            for step in range(15):
                execution.tool_call(f"t{step}")
        time.sleep(0.6)
        down = client.stats()
        self.assertGreater(down["pending"], 0)
        self.assertGreater(down["failed_batches"], 0)
        self.start_server()
        self.assertTrue(client.close(timeout=20))
        item = self.executions()["outage"]
        self.assertEqual((item["event_count"], item["status"]), (17, "succeeded"))  # exactly once each
        self.assertEqual(client.stats()["dropped"], 0)

    def test_overflow_drops_oldest_counts_it_and_reports_the_loss_to_studio(self):
        client = StudioClient(self.url, self.token, buffered=True, max_buffer=5, batch_size=5, retries=0, flush_interval=0.1)
        execution = client.execution("overflow", agent="lossy")
        for step in range(20):  # the server is down; the buffer holds five
            execution.tool_call(f"t{step}")
        self.assertGreaterEqual(client.stats()["dropped"], 15)
        self.start_server()
        self.assertTrue(client.close(timeout=20))
        self.assertEqual(client.stats()["pending"], 0)
        detail = self.get(f"/v1/external-executions/{self.executions()['overflow']['id']}").json()
        losses = [e["payload"].get("sdk_telemetry_loss") for e in detail["events"] if "sdk_telemetry_loss" in e["payload"]]
        self.assertEqual(len(losses), 1)
        self.assertGreaterEqual(losses[0], 15)  # Studio shows that data is missing, not a silently shorter trace

    def test_client_side_redaction_happens_before_transmission(self):
        self.start_server()
        client = StudioClient(self.url, self.token, redact_keys=r"(internal_note|secret)")
        with client.execution("redact", agent="careful") as execution:
            execution.tool_call("lookup", {"internal_note": "never leaves the process", "order": "A1"})
        detail = self.get(f"/v1/external-executions/{self.executions()['redact']['id']}").json()
        call = next(e for e in detail["events"] if e["kind"] == "tool_call")
        self.assertEqual(call["payload"]["args"]["internal_note"], "[REDACTED]")
        self.assertEqual(call["payload"]["args"]["order"], "A1")
        self.assertNotIn("never leaves the process", str(detail))

    def test_a_rejected_batch_is_counted_and_not_retried_forever(self):
        self.start_server()
        client = StudioClient(self.url, "afk_deadbeef.notatoken", buffered=True, retries=0, flush_interval=0.1)
        client.execution("denied", agent="x").tool_call("t")
        time.sleep(0.8)
        stats = client.stats()
        self.assertEqual((stats["pending"], stats["dropped"]), (0, 1))
        self.assertGreaterEqual(stats["failed_batches"], 1)
        client.close(timeout=2)
        with self.assertRaises(StudioError) as ctx:
            StudioClient(self.url, "afk_deadbeef.notatoken", retries=0).send([])
        self.assertEqual(ctx.exception.status, 401)


if __name__ == "__main__":
    unittest.main()
