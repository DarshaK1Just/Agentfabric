"""Settle: a debt is paid once, however many agents try, crash or retry.

Most safeguards give each *call* or each *run* an idempotency key. Two agents working on the same order then hold two different
keys, and the customer is paid twice. Here the key names the *debt* ("the refund for order A17"), so every agent, process and restart
arrives at the same key. The first caller fixes the terms; a later caller with other terms is refused, never merged.

What can be promised depends on the provider, and ``settle`` does not pretend otherwise:

* The provider honours idempotency keys: a lost reply is sent again with the same key. It is paid once, and the caller learns that it was.
* It does not: exactly one caller may ever send, once. If the reply is lost and the record cannot be found, the answer is ``unsure``
  until a person resolves it. Nothing can do better without the provider's help.

A payment made outside ``settle`` (a person in the provider's own console) is not covered. ``find`` narrows that window; it cannot close it.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import sqlite3
import time
from typing import Any

from ..codec import canonical, digest

DONE, UNSURE, PROBLEM, CONFLICT = "done", "unsure", "problem", "conflict"


class Lost(Exception):
    """Raise from ``send`` or ``find`` when there is no trustworthy reply. The action may or may not have happened."""


class Refused(Exception):
    """Raise from ``send`` only when the provider certainly did nothing, for example because it rejected the arguments."""


@dataclass(frozen=True)
class Outcome:
    status: str             # done | unsure | problem | conflict
    key: str
    proof: str = ""         # read_back: found in the provider's records. reply: only the provider's answer. person: resolved by hand
    record: Any = None
    detail: str = ""


class Settler:
    """Share one database file between all agents on a machine. ``step`` is called before each transaction; the explorer uses it."""

    def __init__(self, path, *, namespace="default", step=lambda name: None, clock=time.time, synchronous="FULL"):
        if synchronous not in ("FULL", "OFF"):
            raise ValueError("synchronous must be FULL or OFF")
        self.path, self.namespace, self._step, self._clock, self._sync = str(path), namespace, step, clock, synchronous
        with self._transaction("open") as db:
            db.execute("CREATE TABLE IF NOT EXISTS debts(key TEXT PRIMARY KEY, debt TEXT NOT NULL, terms TEXT NOT NULL, state TEXT NOT NULL "
                       "CHECK(state IN ('open','sending','settled')), proof TEXT, record TEXT, created REAL NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS history(seq INTEGER PRIMARY KEY, key TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL, at REAL NOT NULL)")

    @contextmanager
    def _transaction(self, name):
        self._step(name)
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute(f"PRAGMA synchronous={self._sync}")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        finally:
            db.close()          # an unfinished transaction is rolled back

    def key(self, debt):
        return digest([self.namespace, debt])

    def _note(self, db, key, event, detail=""):
        db.execute("INSERT INTO history(key,event,detail,at) VALUES (?,?,?,?)", (key, event, detail, self._clock()))

    def _claim(self, key, debt, terms):
        with self._transaction("claim") as db:
            row = db.execute("SELECT * FROM debts WHERE key=?", (key,)).fetchone()
            if row is None:
                db.execute("INSERT INTO debts VALUES (?,?,?,'open',NULL,NULL,?)", (key, _text(debt), terms, self._clock()))
                self._note(db, key, "claimed")
                row = db.execute("SELECT * FROM debts WHERE key=?", (key,)).fetchone()
            elif row["terms"] != terms:
                self._note(db, key, "conflict", terms)
            return dict(row)

    def _move(self, key, old, new, event):
        """Atomic. False when someone else got there first."""
        with self._transaction(event) as db:
            moved = db.execute("UPDATE debts SET state=? WHERE key=? AND state=?", (new, key, old)).rowcount == 1
            if moved:
                self._note(db, key, event)
            return moved

    def _finish(self, key, proof, record):
        text = _text(record)
        with self._transaction("settled") as db:
            if db.execute("UPDATE debts SET state='settled', proof=?, record=? WHERE key=? AND state<>'settled'", (proof, text, key)).rowcount:
                self._note(db, key, "settled", proof)
            row = db.execute("SELECT * FROM debts WHERE key=?", (key,)).fetchone()
        return Outcome(DONE, key, row["proof"], _load(row["record"]))

    def settle(self, debt, terms, send, *, find=None, matches=None, provider_dedupes=False, keeps_keys_for=86400, attempts=4):
        """Settle ``debt`` on ``terms`` and say what is known.

        ``send(key)`` performs the action and returns the provider's reply. ``find()`` returns the provider's records for this debt;
        without it, a reply is the only proof. ``matches(record)`` says whether a record has the right terms. ``provider_dedupes`` must be
        true only if the provider honours the key, for at least ``keeps_keys_for`` seconds.
        """
        key, wanted = self.key(debt), _text(terms)
        row = self._claim(key, debt, wanted)
        if row["terms"] != wanted:
            return Outcome(CONFLICT, key, detail="This debt is already being settled on other terms: " + row["terms"])
        if row["state"] == "settled":
            return Outcome(DONE, key, row["proof"], _load(row["record"]), "Already settled; nothing was sent.")
        # Past the provider's memory a repeated key is a new payment, so the key no longer protects a repeat.
        repeatable = provider_dedupes and self._clock() - row["created"] < keeps_keys_for
        may_send = row["state"] == "open" and (repeatable or not provider_dedupes)
        for attempt in range(attempts):
            if find:
                try:
                    records = list(find())
                except Lost:
                    continue            # never act without being able to look
                if len(records) > 1 or (records and matches and not matches(records[0])):
                    return Outcome(PROBLEM, key, "read_back", records, "The provider's records do not show this debt settled once on these terms.")
                if records:
                    return self._finish(key, "read_back", records[0])
            if not may_send:
                if not find:
                    break
                continue
            if not repeatable and not self._move(key, "open", "sending", "sending"):
                may_send = False        # another agent holds the only permission to send
                continue
            may_send = repeatable
            try:
                reply = send(key)
            except Lost:
                continue
            except Refused as exc:
                if not repeatable:
                    self._move(key, "sending", "open", "refused")
                return Outcome(PROBLEM, key, "reply", detail=f"The provider refused: {exc}")
            if not find:
                return self._finish(key, "reply", reply)
        return Outcome(UNSURE, key, detail="It may or may not have happened. Do not repeat it by other means; look it up or ask a person.")

    def resolve(self, debt, happened, by, record=None):
        """A person who looked says what happened. ``happened=False`` allows one new attempt."""
        if type(happened) is not bool or not str(by).strip():
            raise ValueError("Say whether it happened, and who looked")
        key = self.key(debt)
        with self._transaction("resolve") as db:
            changed = db.execute("UPDATE debts SET state=?, proof=?, record=?, created=? WHERE key=? AND state<>'settled'",
                                 ("settled" if happened else "open", "person" if happened else None, _text(record) if happened else None,
                                  self._clock(), key)).rowcount
            if not changed:
                raise ValueError("No unsettled debt with that name")
            self._note(db, key, "resolved_happened" if happened else "resolved_not_happened", str(by))

    def history(self, debt):
        with self._transaction("history") as db:
            return [(r["event"], r["detail"]) for r in db.execute("SELECT * FROM history WHERE key=? ORDER BY seq", (self.key(debt),))]


def _text(value):
    text = canonical(value)
    return text.decode() if isinstance(text, bytes) else text


def _load(text):
    import json
    return None if text is None else json.loads(text)
