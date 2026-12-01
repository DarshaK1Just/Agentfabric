"""Run only in the disposable local cluster runner (tests restart the server)."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg

from agentfabric import Runtime, ToolRegistry
from agentfabric.errors import IntegrityError, InvalidTransition, RuntimeBusy
from agentfabric.postgres import PostgresStore
from agentfabric.state import effect_key
from examples.durable_demo import _apply_provider_effect, _initialize_ledger

DSN = os.environ["AGENTFABRIC_S02_DSN"]
DEF = {"schema_version": 1, "name": "receipt", "version": "1", "steps": [
    {"id": "emit", "tool": "local-receipt", "version": "1", "kind": "effect"}]}
PURE = dict(DEF, steps=[dict(DEF["steps"][0], kind="pure", tool="double")])


def worker(ns, path, phase="complete", entered=None, release=None):
    def callback(ctx):
        with Runtime.from_store(PostgresStore(DSN)) as reader:
            history = reader.events(ns, "effect")
            assert history[-1]["kind"] == "EffectIntent"
            assert history[-1]["payload"]["effect_key"] == ctx.effect_key
        # Separate durable entry counter detects a second dispatch even before a receipt.
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO entries VALUES (?)", (ctx.effect_key,))
        if phase == "intent":
            os._exit(62)
        if entered is not None:
            entered.set()
            assert release.wait(10)
        receipt = _apply_provider_effect(path, ctx)
        if phase == "receipt":
            os._exit(63)
        return receipt

    tools = ToolRegistry()
    tools.register("local-receipt", "1", "effect", callback)
    store = PostgresStore(DSN, synthetic_effects=True)
    with Runtime.from_store(store, tools) as rt:
        claim = store.claim_next(ns, 1 if phase != "complete" else 30)
        assert claim and claim[:2] == (ns, "effect")
        if phase == "before":
            os._exit(61)
        return rt.run(*claim[:2])


def restart():
    pg = Path(os.environ["AF_PGBIN"]) / "pg_ctl"
    base = [str(pg), "-D", os.environ["AF_PGDATA"], "-w"]
    subprocess.run(base + ["-m", "immediate", "stop"], check=True, timeout=15)
    subprocess.run(base + ["-l", os.environ["AF_PGLOG"], "-o",
                           "-h 127.0.0.1 -p " + os.environ["AF_PGPORT"] + " -k ''", "start"],
                   check=True, timeout=15)


def wait_expiry(ns):
    with psycopg.connect(DSN) as db:
        seconds, = db.execute("SELECT extract(epoch FROM expires_at-clock_timestamp()) "
                              "FROM af_public_pure_v1.runs WHERE namespace=%s AND run_id='effect'",
                              (ns,)).fetchone()
    assert seconds <= 1
    time.sleep(max(0, float(seconds)) + 0.03)


class Effects(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        PostgresStore.initialize(DSN)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.db"
        _initialize_ledger(self.path)
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE entries (key TEXT NOT NULL)")

    def admit(self, ns):
        with Runtime.from_store(PostgresStore(DSN, synthetic_effects=True)) as rt:
            state = rt.submit(ns, "effect", DEF, {"amount": 17})
            return effect_key(state, "emit")

    def counts(self, key):
        with sqlite3.connect(self.path) as db:
            return (db.execute("SELECT count(*) FROM entries WHERE key=?", (key,)).fetchone()[0],
                    db.execute("SELECT count(*) FROM effects WHERE effect_key=?", (key,)).fetchone()[0])

    def test_normal_and_default_exclusion(self):
        key = self.admit("normal")
        pure = PostgresStore(DSN)
        with Runtime.from_store(pure) as rt:
            self.assertIsNone(pure.claim("normal", "effect", 1))
            self.assertIsNone(pure.claim_next("normal", 1))
            self.assertEqual(rt.replay("normal", "effect")["status"], "pending")
        state = worker("normal", self.path)
        self.assertEqual(state["status"], "succeeded")
        self.assertEqual(self.counts(key), (1, 1))

    def assert_parked(self, ns, key):
        store = PostgresStore(DSN, synthetic_effects=True)
        with Runtime.from_store(store) as rt:
            self.assertEqual(rt.replay(ns, "effect")["status"], "uncertain")
            self.assertIsNone(store.claim(ns, "effect", 30))
            self.assertIsNone(store.claim_next(ns, 30))
            with self.assertRaises(InvalidTransition):
                rt.resolve_effect(ns, "effect", "emit", key, attempt=1, outcome="not_applied",
                                  evidence={"source": "synthetic", "reference": "empty"})
            self.assertEqual([e["kind"] for e in rt.events(ns, "effect")],
                             ["RunAdmitted", "EffectIntent", "EffectUncertain"])
            rt.submit(ns, "pure", PURE, {})
            self.assertEqual(store.claim_next(ns, 30), (ns, "pure", 1))

    def test_process_crash_boundaries(self):
        for phase, code, status, expected in (
                ("before", 61, "succeeded", (1, 1)), ("intent", 62, "uncertain", (1, 0)),
                ("receipt", 63, "uncertain", (1, 1))):
            with self.subTest(phase=phase):
                key = self.admit(phase)
                child = subprocess.run([sys.executable, "-m", "integration.pg_effects",
                                        phase, str(self.path)], timeout=10)
                self.assertEqual(child.returncode, code)
                restart()
                wait_expiry(phase)
                self.assertEqual(worker(phase, self.path)["status"], status)
                restart()
                if status == "uncertain":
                    self.assert_parked(phase, key)
                self.assertEqual(self.counts(key), expected)

    def test_late_first_receipt_after_takeover(self):
        ns = "late"
        key = self.admit(ns)
        entered, release = threading.Event(), threading.Event()
        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(worker, ns, self.path, "pause", entered, release)
            try:
                self.assertTrue(entered.wait(5))
                wait_expiry(ns)
                self.assertEqual(worker(ns, self.path)["status"], "uncertain")
                self.assertEqual(self.counts(key), (1, 0))
            finally:
                release.set()
            with self.assertRaises(RuntimeBusy):
                job.result(timeout=5)
        self.assert_parked(ns, key)
        self.assertEqual(self.counts(key), (1, 1))

    def test_resolution_cannot_mutate_live_intent_or_held_history(self):
        ns = "resolution"
        key = self.admit(ns)
        store = PostgresStore(DSN, synthetic_effects=True)
        with Runtime.from_store(store) as rt:
            self.assertEqual(store.claim(ns, "effect", 30), 1)
            store.append(ns, "effect", 1, "EffectIntent", {"step_id": "emit", "effect_key": key})
            with self.assertRaises(InvalidTransition):
                rt.resolve_effect(ns, "effect", "emit", key, attempt=1, outcome="not_applied",
                                  evidence={"source": "synthetic", "reference": "empty"})
            self.assertEqual(rt.replay(ns, "effect")["seq"], 2)
            self.assertEqual(rt.run(ns, "effect")["status"], "uncertain")
            with self.assertRaises(InvalidTransition):
                store.append(ns, "effect", 3, "EffectResolved", {})
            # A parked handle can immediately give way to independent pure work.
            rt.submit(ns, "pure", PURE, {})
            self.assertEqual(store.claim_next(ns, 30), (ns, "pure", 1))
        with psycopg.connect(DSN) as db:
            db.execute("UPDATE af_public_pure_v1.runs SET held=false, expires_at=clock_timestamp() "
                       "WHERE namespace=%s AND run_id='effect'", (ns,))
        store = PostgresStore(DSN, synthetic_effects=True)
        with Runtime.from_store(store) as rt:
            with self.assertRaises(IntegrityError):
                store.claim(ns, "effect", 30)
            with self.assertRaises(IntegrityError):
                rt.replay(ns, "effect")

    def test_false_eligibility_rolls_back_claim(self):
        self.admit("corrupt")
        with psycopg.connect(DSN) as db:
            db.execute("UPDATE af_public_pure_v1.runs SET requires_effect=false WHERE namespace='corrupt'")
        store = PostgresStore(DSN)
        with Runtime.from_store(store) as rt:
            with self.assertRaises(IntegrityError):
                store.claim_next("corrupt", 30)
            with self.assertRaises(IntegrityError):
                rt.replay("corrupt", "effect")
        with psycopg.connect(DSN) as db:
            self.assertEqual(db.execute("SELECT fence FROM af_public_pure_v1.runs "
                                        "WHERE namespace='corrupt'").fetchone(), (0,))


if __name__ == "__main__":
    worker(sys.argv[1], Path(sys.argv[2]), sys.argv[1])
