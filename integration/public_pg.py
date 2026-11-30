"""Run explicitly against a fresh disposable PostgreSQL database."""
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg

from agentfabric import Runtime, ToolRegistry
from agentfabric.errors import IdentityConflict, IntegrityError, InvalidTransition, RuntimeBusy, RunNotFound, ValidationError
from agentfabric.postgres import PostgresStore

DSN = os.environ["AGENTFABRIC_S02_DSN"]
DEF = {"schema_version": 1, "name": "math", "version": "1",
       "steps": [{"id": "a", "kind": "pure", "tool": "double", "version": "1"}]}


def registry():
    tools = ToolRegistry()
    tools.register("double", "1", "pure", lambda ctx: ctx.inputs["n"] * 2)
    return tools


class PublicPg(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        PostgresStore.initialize(DSN)

    def test_worker_and_provider_free_reopen(self):
        with tempfile.TemporaryDirectory() as tmp, Runtime(Path(tmp)/"s.db", registry()) as sqlite:
            sqlite.submit("demo", "fresh", DEF, {"n": 21})
            expected = sqlite.run("demo", "fresh")
            for _ in range(2):
                with Runtime.from_store(PostgresStore(DSN)) as admit:
                    self.assertEqual(admit.submit("demo", "fresh", DEF, {"n": 21})["seq"], 1)
            subprocess.run([sys.executable, "-m", "examples.pg_pure", "worker", "demo", "fresh"],
                           check=True, timeout=15)
            with Runtime.from_store(PostgresStore(DSN)) as reader:
                self.assertEqual(reader.replay("demo", "fresh", use_checkpoint=False), expected)
                self.assertEqual(reader.events("demo", "fresh"), sqlite.events("demo", "fresh"))
        with psycopg.connect(DSN) as db:
            db.execute("UPDATE af_public_pure_v1.runs SET head_hash='bad' WHERE run_id='fresh'")
        with Runtime.from_store(PostgresStore(DSN)) as reader, self.assertRaises(IntegrityError):
            reader.replay("demo", "fresh")

    def test_fence_and_predecessor(self):
        old, new = PostgresStore(DSN), PostgresStore(DSN)
        with Runtime.from_store(old, registry()) as a, Runtime.from_store(new, registry()) as b:
            a.submit("demo", "takeover", DEF, {"n": 21})
            self.assertEqual(old.claim("demo", "takeover", 30), 1)
            self.assertIsNone(new.claim("demo", "takeover", 30))
            with psycopg.connect(DSN) as db:
                db.execute("UPDATE af_public_pure_v1.runs SET expires_at=clock_timestamp() "
                           "WHERE run_id='takeover'")
            self.assertEqual(new.claim("demo", "takeover", 30), 2)
            with self.assertRaises(RuntimeBusy):
                a.run("demo", "takeover")
            with self.assertRaises(InvalidTransition):
                new.append("demo", "takeover", 0, "PureStarted", {"step_id": "a"})
            self.assertEqual(len(b.events("demo", "takeover")), 1)
            self.assertEqual(b.run("demo", "takeover")["status"], "succeeded")
            self.assertIsNone(new.claim("demo", "takeover", 30))

    def test_external_rejected(self):
        mixed = dict(DEF, steps=DEF["steps"] + [dict(DEF["steps"][0], id="b", kind="effect")])
        with Runtime.from_store(PostgresStore(DSN)) as rt:
            with self.assertRaisesRegex(ValidationError, "pure"):
                rt.submit("demo", "effect", mixed, {})
            with self.assertRaises(RunNotFound):
                rt.replay("demo", "effect")

    def test_racing_identity(self):
        for key, values in [("equal", [1, 1]), ("different", [1, True])]:
            gate = threading.Barrier(2)
            def submit(i):
                definition = dict(DEF, steps=[dict(DEF["steps"][0], args={})]) if i else DEF
                with Runtime.from_store(PostgresStore(DSN)) as rt:
                    gate.wait(timeout=5)
                    try:
                        return rt.submit("race", key, definition, {"n": values[i]})["seq"]
                    except IdentityConflict:
                        return "conflict"
            with ThreadPoolExecutor(2) as workers:
                outcomes = list(workers.map(submit, range(2)))
            self.assertCountEqual(outcomes, [1, 1 if key == "equal" else "conflict"])
            with Runtime.from_store(PostgresStore(DSN)) as rt:
                self.assertEqual(len(rt.events("race", key)), 1)

    def test_failed_publication_rolls_back_admission_and_append(self):
        store = PostgresStore(DSN)
        with Runtime.from_store(store, registry()) as rt, psycopg.connect(DSN, autocommit=True) as db:
            # Real database errors at both transaction boundaries. Constraints are
            # scoped to this fixture's identity and removed even on assertion failure.
            db.execute("""ALTER TABLE af_public_pure_v1.events ADD CONSTRAINT block_event CHECK (run_id <> 'rollback')""")
            try:
                with self.assertRaises(psycopg.errors.CheckViolation):
                    rt.submit("demo", "rollback", DEF, {"n": 21})
                with self.assertRaises(RunNotFound):
                    rt.replay("demo", "rollback")
                self.assertIsNone(store.claim("demo", "rollback", 30))
            finally:
                db.execute("ALTER TABLE af_public_pure_v1.events DROP CONSTRAINT block_event")
            rt.submit("demo", "rollback", DEF, {"n": 21})
            store.claim("demo", "rollback", 30)
            db.execute("""ALTER TABLE af_public_pure_v1.runs ADD CONSTRAINT block_projection
                CHECK (run_id <> 'rollback' OR seq = 1)""")
            try:
                with self.assertRaises(psycopg.errors.CheckViolation):
                    rt.run("demo", "rollback")
                self.assertEqual(len(rt.events("demo", "rollback")), 1)
            finally:
                db.execute("ALTER TABLE af_public_pure_v1.runs DROP CONSTRAINT block_projection")
            self.assertEqual(rt.run("demo", "rollback")["seq"], 3)

    def test_old_callback_cannot_publish_after_replacement(self):
        entered, release = threading.Event(), threading.Event()

        def delayed(ctx):
            entered.set()
            if not release.wait(10):
                raise AssertionError("Replacement never released the callback")
            return 999

        def run_old():
            store = PostgresStore(DSN)
            tools = ToolRegistry()
            tools.register("double", "1", "pure", delayed)
            with Runtime.from_store(store, tools) as old:
                old.submit("demo", "paused", DEF, {"n": 21})
                self.assertEqual(store.claim("demo", "paused", 30), 1)
                old.run("demo", "paused")

        with ThreadPoolExecutor(1) as workers:
            job = workers.submit(run_old)
            try:
                self.assertTrue(entered.wait(5))
                with psycopg.connect(DSN) as db:
                    db.execute("UPDATE af_public_pure_v1.runs SET expires_at=clock_timestamp() "
                               "WHERE run_id='paused'")
                replacement = PostgresStore(DSN)
                with Runtime.from_store(replacement, registry()) as rt:
                    self.assertEqual(replacement.claim("demo", "paused", 30), 2)
                    self.assertEqual(rt.run("demo", "paused")["steps"]["a"]["result"], 42)
            finally:
                release.set()
            with self.assertRaises(RuntimeBusy):
                job.result(timeout=5)
        with Runtime.from_store(PostgresStore(DSN)) as rt:
            self.assertEqual([event["kind"] for event in rt.events("demo", "paused")],
                             ["RunAdmitted", "PureStarted", "PureRecovered",
                              "PureStarted", "StepSucceeded"])

    def test_live_claim_preserves_first_handle_and_leaves_second_available(self):
        store, observer = PostgresStore(DSN), PostgresStore(DSN)
        with Runtime.from_store(store, registry()) as rt, Runtime.from_store(observer):
            for key in ("first", "second"):
                rt.submit("live", key, DEF, {"n": 21})
            self.assertEqual(store.claim("live", "first", 30), 1)
            self.assertIsNone(store.claim("live", "second", 30))
            self.assertIsNone(observer.claim("live", "first", 30))
            self.assertEqual(observer.claim("live", "second", 30), 1)
            self.assertEqual(rt.run("live", "first")["status"], "succeeded")

    def test_store_reusable_after_terminal(self):
        store = PostgresStore(DSN)
        with Runtime.from_store(store, registry()) as rt:
            for key in ("first", "second"):
                rt.submit("terminal", key, DEF, {"n": 21})
                self.assertEqual(store.claim("terminal", key, 30), 1)
                self.assertEqual(rt.run("terminal", key)["status"], "succeeded")

    def test_store_reusable_after_expiry_or_supersession(self):
        for superseded in (False, True):
            ns = "superseded" if superseded else "expired"
            store, other = PostgresStore(DSN), PostgresStore(DSN)
            with Runtime.from_store(store, registry()) as rt, Runtime.from_store(other, registry()) as replacement:
                for key in ("first", "second"):
                    rt.submit(ns, key, DEF, {"n": 21})
                self.assertEqual(store.claim(ns, "first", 30), 1)
                with psycopg.connect(DSN) as db:
                    db.execute("UPDATE af_public_pure_v1.runs SET expires_at=clock_timestamp() "
                               "WHERE namespace=%s AND run_id='first'", (ns,))
                if superseded:
                    self.assertEqual(other.claim(ns, "first", 30), 2)
                self.assertEqual(store.claim(ns, "second", 30), 1)
                with self.assertRaises(RuntimeBusy):
                    rt.run(ns, "first")
                self.assertEqual(rt.run(ns, "second")["status"], "succeeded")
                if not superseded:
                    self.assertEqual(other.claim(ns, "first", 30), 2)
                self.assertEqual(replacement.run(ns, "first")["status"], "succeeded")
