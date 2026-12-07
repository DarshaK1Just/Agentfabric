"""Distributed-correctness tests for the job queue: database-clock leases, continuous renewal, conditional fencing,
fair admission, pooling and backoff. They run on whichever backend the suite is using (SQLite by default, PostgreSQL
with AGENTFABRIC_STUDIO_TEST_BACKEND=postgres), so both engines are held to the same contract."""
import os
import threading
import time
import unittest
import uuid
from unittest import mock

from .helpers import StudioCase, has_module, studio_required

if has_module("fastapi"):
    from agentfabric.studio import jobs, pgdb
    from agentfabric.studio.db import epoch_sql
    from agentfabric.studio.worker import idle_wait
    from agentfabric.studio.config import Settings


@studio_required
class LeaseTests(StudioCase):
    def submit(self, n=1, workspace=None):
        return [jobs.submit(self.conn, workspace or self.workspace, "scenario_run", {"n": n, "i": i},
                            f"idem-{uuid.uuid4().hex}")[0] for i in range(n)]

    def db_now(self):
        return self.conn.execute(f"SELECT {epoch_sql(self.conn)}").fetchone()[0]

    def test_lease_expiry_follows_the_database_clock_not_the_workers(self):
        self.submit()
        with mock.patch("time.time", return_value=time.time() + 7200):  # a worker whose clock is two hours fast
            job = jobs.claim(self.conn, "fast-clock", 30)
            expires = self.conn.execute("SELECT lease_expires_ts FROM jobs WHERE id=?", (job["id"],)).fetchone()[0]
        self.assertLess(abs(expires - (self.db_now() + 30)), 5, "the lease must be anchored to the database clock")
        with mock.patch("time.time", return_value=time.time() - 7200):  # a requeueing host two hours slow
            self.assertIsNone(jobs.claim(self.conn, "slow-clock", 30), "a live lease must not look expired to a skewed host")

    def test_an_expired_owner_cannot_renew_or_finish_even_before_anyone_reclaims(self):
        self.submit()
        job = jobs.claim(self.conn, "a", 0.3)
        time.sleep(0.6)
        with self.assertRaises(jobs.StaleLease):
            jobs.renew(self.conn, job["id"], "a", job["lease_epoch"], 30)
        with self.assertRaises(jobs.StaleLease):
            jobs.finish_ok(self.conn, job["id"], "a", job["lease_epoch"], {})
        with self.assertRaises(jobs.StaleLease):
            jobs.finish_error(self.conn, job["id"], "a", job["lease_epoch"], "x", retryable=False)
        self.assertEqual(self.get(f"/v1/jobs/{job['id']}").json()["status"], "running")  # nobody wrote an outcome

    def test_only_the_current_epoch_may_record_an_outcome(self):
        self.submit()
        first = jobs.claim(self.conn, "a", 0.2)
        time.sleep(0.5)
        second = jobs.claim(self.conn, "b", 30)
        self.assertEqual((second["id"], second["lease_epoch"]), (first["id"], first["lease_epoch"] + 1))
        with self.assertRaises(jobs.StaleLease):
            jobs.finish_ok(self.conn, first["id"], "a", first["lease_epoch"], {"from": "stale"})
        with self.assertRaises(jobs.StaleLease):
            jobs.finish_ok(self.conn, first["id"], "b", first["lease_epoch"], {"wrong": "epoch"})
        jobs.finish_ok(self.conn, second["id"], "b", second["lease_epoch"], {"from": "current"})
        self.assertEqual(self.get(f"/v1/jobs/{first['id']}").json()["result"], {"from": "current"})

    def test_a_lease_keeper_keeps_any_job_alive_far_beyond_one_lease(self):
        from agentfabric.studio.db import connect
        self.submit()
        job = jobs.claim(self.conn, "a", 0.6)
        with jobs.LeaseKeeper(lambda: connect(self.settings.control_db), job, "a", 0.6) as keeper:
            time.sleep(2.4)  # four lease periods of "work"
            self.assertFalse(keeper.lost)
            self.assertIsNone(jobs.claim(self.conn, "thief", 30), "the job was requeued while its worker was alive")
            jobs.check_cancel(self.conn, job["id"])
        jobs.finish_ok(self.conn, job["id"], "a", job["lease_epoch"], {"ok": True})

    def test_a_lost_lease_stops_the_job_at_the_next_boundary_and_blocks_its_outcome(self):
        from agentfabric.studio.db import connect
        self.submit()
        job = jobs.claim(self.conn, "a", 0.6)
        with jobs.LeaseKeeper(lambda: connect(self.settings.control_db), job, "a", 0.6) as keeper:
            self.conn.execute("UPDATE jobs SET status='queued', lease_owner=NULL WHERE id=?", (job["id"],))  # reassigned away
            stolen = jobs.claim(self.conn, "b", 30)
            self.assertEqual(stolen["lease_epoch"], job["lease_epoch"] + 1)
            deadline = time.time() + 5
            while not keeper.lost and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(keeper.lost)
            with self.assertRaises(jobs.StaleLease):
                jobs.check_cancel(self.conn, job["id"])  # no further unit of work is dispatched
        with self.assertRaises(jobs.StaleLease):
            jobs.finish_ok(self.conn, job["id"], "a", job["lease_epoch"], {})
        self.assertEqual(self.get(f"/v1/jobs/{job['id']}").json()["status"], "running")  # still b's

    def test_a_workspace_backlog_cannot_starve_another_workspace(self):
        other, _, _ = self.make_workspace("other")
        self.submit(5)
        late = self.submit(1, workspace=other)[0]
        first = jobs.claim(self.conn, "w", 30)  # demo has none running: its oldest job is next
        self.assertEqual(first["workspace_id"], self.workspace)
        second = jobs.claim(self.conn, "w", 30)  # demo now has one running, other has none: other is next
        self.assertEqual(second["id"], late["id"])

    def test_cancel_racing_a_claim_has_exactly_one_winner(self):
        for _ in range(25):
            job = self.submit()[0]
            results = {}
            def cancel():
                from agentfabric.studio.db import connect
                other = connect(self.settings.control_db)
                try:
                    results["outcome"] = jobs.cancel(other, self.workspace, job["id"])[0]
                finally:
                    other.close()

            thread = threading.Thread(target=cancel)
            thread.start()
            claimed = jobs.claim(self.conn, "w", 30)
            thread.join(10)
            response = self.get(f"/v1/jobs/{job['id']}")
            final = response.json()
            self.assertEqual(response.status_code, 200, response.text)
            if results["outcome"] == "cancelled":  # cancel won: the job never ran
                self.assertEqual((final["status"], final["error_code"]), ("failed", "cancelled"))
                self.assertTrue(claimed is None or claimed["id"] != job["id"])
            else:  # claim won: the job is running and the cancel is only a request honoured at a safe boundary
                self.assertEqual((results["outcome"], final["status"], final["cancel_requested"]),
                                 ("cancel_requested", "running", True))
                self.assertEqual(claimed["id"], job["id"])
                jobs.finish_error(self.conn, job["id"], "w", claimed["lease_epoch"], "cancelled", retryable=False)


@studio_required
class RuntimeBehaviourTests(unittest.TestCase):
    def test_idle_backoff_grows_is_capped_and_has_jitter(self):
        settings = Settings(data_dir=__import__("pathlib").Path("."), poll_interval=0.1, max_poll_interval=1.0)
        waits = [idle_wait(settings, n) for n in (0, 1, 2, 3, 10, 50)]
        self.assertLess(waits[0], 0.101)
        self.assertGreater(waits[3], waits[0])
        self.assertTrue(all(w <= 1.0 for w in waits))
        self.assertGreater(len({round(idle_wait(settings, 50), 4) for _ in range(20)}), 1)

    @unittest.skipUnless(os.environ.get("AGENTFABRIC_TEST_DATABASE_URL") and pgdb.psycopg, "needs PostgreSQL")
    def test_the_connection_pool_is_bounded_reuses_connections_and_never_leaks_a_transaction(self):
        base = os.environ["AGENTFABRIC_TEST_DATABASE_URL"]
        url = base + ("&" if "?" in base else "?") + "application_name=pool_" + uuid.uuid4().hex[:8]
        with mock.patch.dict(os.environ, {"AGENTFABRIC_DB_POOL_SIZE": "2"}):
            first, second = pgdb.connect(url), pgdb.connect(url)
            try:
                started = time.monotonic()
                pool = pgdb._pool(url)
                with self.assertRaises(pgdb.PoolExhausted):
                    pool.acquire(timeout=0.3)
                self.assertLess(time.monotonic() - started, 3)
                pid = first._conn.info.backend_pid
                first.execute("BEGIN")
                first.execute("CREATE TEMP TABLE leak_probe(x int)")
                first.close()  # returned mid-transaction: must be rolled back, not handed on dirty
                again = pgdb.connect(url)
                self.assertEqual(again._conn.info.backend_pid, pid)  # reused, not reconnected
                self.assertFalse(again.in_transaction)
                self.assertIsNone(again.execute("SELECT to_regclass('pg_temp.leak_probe')").fetchone()[0])
                again.close()
            finally:
                second.close()
                pgdb.close_pool(url)


if __name__ == "__main__":
    unittest.main()
