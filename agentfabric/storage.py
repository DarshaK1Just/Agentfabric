"""Transactional local journal. The event history is the source of truth.

Only one cooperating Runtime may own a database at a time. SQLite transactions
are intentionally short; the separate inode lock stays held during tool calls.
"""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import weakref

from .codec import canonical, clone, digest, identifier, validate_definition
from .errors import (
    IdentityConflict, IntegrityError, InvalidTransition, RunNotFound, RuntimeBusy,
    ValidationError,
)
from .state import reduce_event


SCHEMA_VERSION = 2
APPLICATION_ID = 0x41464231
ZERO_HASH = "0" * 64
_OWNER_GUARD = threading.Lock()
_OWNERS = weakref.WeakSet()


def _after_fork_child():
    # before-fork holds the guard, so registration/open/close cannot be halfway
    # through a descriptor change in another thread. Never call SQLite here.
    try:
        for owner in list(_OWNERS):
            owner._detach_after_fork()
        _OWNERS.clear()
    finally:
        _OWNER_GUARD.release()


os.register_at_fork(before=_OWNER_GUARD.acquire,
                    after_in_parent=_OWNER_GUARD.release,
                    after_in_child=_after_fork_child)


def _encode(value):
    # User values are bounded individually. An internal state contains many of them.
    return canonical(value, max_bytes=None, max_depth=80)


def _decode(value):
    def unique(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = item
        return result

    try:
        parsed = json.loads(value, object_pairs_hook=unique)
        if _encode(parsed) != value:
            raise ValueError("noncanonical stored JSON")
        return parsed
    except (TypeError, ValueError, RecursionError, ValidationError) as exc:
        raise IntegrityError("Invalid stored JSON") from exc


def event_hash(namespace, run_id, seq, kind, payload, previous_hash):
    envelope = {"namespace": namespace, "run_id": run_id, "seq": seq,
                "kind": kind, "payload": payload, "previous_hash": previous_hash}
    return hashlib.sha256(_encode(envelope).encode("utf-8")).hexdigest()


def verify_history(namespace, run_id, row, history, checkpoint=None, at_seq=None):
    """Verify a storage snapshot against public journal and projection semantics."""
    if not history or len(history) != row["seq"]:
        raise IntegrityError("Journal length disagrees with run head")
    state, captured, previous_hash = None, None, ZERO_HASH
    for event in history:
        seq = event["seq"]
        if seq != (1 if state is None else state["seq"] + 1):
            raise IntegrityError("Journal sequence gap")
        try:
            expected_hash = event_hash(
                namespace, run_id, seq, event["kind"], event["payload"], previous_hash
            )
        except (ValidationError, TypeError, ValueError, RecursionError, OverflowError) as exc:
            raise IntegrityError("Journal contains an invalid hash envelope") from exc
        if event["previous_hash"] != previous_hash or event["hash"] != expected_hash:
            raise IntegrityError("Journal hash chain mismatch")
        try:
            state = reduce_event(state, event["kind"], event["payload"], seq)
        except (ValidationError, InvalidTransition, KeyError, TypeError) as exc:
            raise IntegrityError("Journal contains an invalid transition") from exc
        previous_hash = expected_hash
        if checkpoint and seq == checkpoint["seq"]:
            snapshot = _decode(checkpoint["state_json"])
            if (checkpoint["prefix_hash"] != expected_hash
                    or checkpoint["state_hash"] != digest(snapshot)
                    or _encode(snapshot) != _encode(state)):
                raise IntegrityError("Checkpoint disagrees with its verified historical prefix")
            state = snapshot
        if seq == at_seq:
            captured = state
    if (row["head_hash"] != previous_hash or row["state_json"] != _encode(state)
            or state["namespace"] != namespace or state["run_id"] != run_id
            or row["definition_json"] != canonical(state["definition"])
            or row["input_json"] != canonical(state["inputs"])):
        raise IntegrityError("Run projection disagrees with verified journal")
    return captured if at_seq is not None else state


class Store:
    """Internal journal API; callers must not share a connection across fork/thread."""

    def __init__(self, path, *, existing_only=False, read_only=False):
        existing_only = existing_only or read_only
        if str(path) == ":memory:":
            raise ValidationError("A persistent local database path is required")
        self.path = Path(path).expanduser().resolve()
        self._pid = os.getpid()
        self._thread = threading.get_ident()
        self._closed = False
        self._existing_only = existing_only
        self._fd = None
        self.connection = None
        try:
            with _OWNER_GUARD:
                flags = (os.O_RDONLY if read_only else os.O_RDWR) | os.O_CLOEXEC
                if not existing_only:
                    flags |= os.O_CREAT
                self._fd = os.open(self.path, flags, 0o600)
                _OWNERS.add(self)
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeBusy("Another runtime owns this database") from exc
            mode = "ro" if read_only else "rw"
            connection_path = self.path.as_uri() + f"?mode={mode}" if existing_only else self.path
            self.connection = sqlite3.connect(connection_path, uri=existing_only,
                                              timeout=1.0, isolation_level=None)
            self.connection.row_factory = sqlite3.Row
            version = self.connection.execute("PRAGMA user_version").fetchone()[0]
            app_id = self.connection.execute("PRAGMA application_id").fetchone()[0]
            if read_only:
                if version != SCHEMA_VERSION or app_id != APPLICATION_ID:
                    raise IntegrityError("An initialized AgentFabric database is required")
                return
            objects = self.connection.execute(
                "SELECT name FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'"
            ).fetchall()
            if version not in (0, SCHEMA_VERSION) or (version and app_id != APPLICATION_ID):
                raise IntegrityError("Unsupported or foreign database schema")
            if version == 0 and (objects or app_id not in (0, APPLICATION_ID)):
                raise IntegrityError("Refusing to initialize a nonempty foreign database")
            self.connection.execute("PRAGMA journal_mode=DELETE")
            self.connection.execute("PRAGMA synchronous=EXTRA")
            self.connection.execute("PRAGMA foreign_keys=ON")
            self.connection.execute("PRAGMA busy_timeout=1000")
            if (self.connection.execute("PRAGMA journal_mode").fetchone()[0] != "delete"
                    or self.connection.execute("PRAGMA synchronous").fetchone()[0] != 3
                    or self.connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1):
                raise IntegrityError("Required SQLite durability settings unavailable")
            if version == 0:
                self._initialize()
        except BaseException:
            self.close()
            raise

    def _initialize(self):
        statements = (
            """CREATE TABLE runs (
                namespace TEXT NOT NULL, run_id TEXT NOT NULL,
                definition_json TEXT NOT NULL, input_json TEXT NOT NULL,
                state_json TEXT NOT NULL, seq INTEGER NOT NULL CHECK(seq > 0),
                head_hash TEXT NOT NULL, PRIMARY KEY(namespace, run_id))""",
            """CREATE TABLE events (
                namespace TEXT NOT NULL, run_id TEXT NOT NULL, seq INTEGER NOT NULL,
                kind TEXT NOT NULL, payload_json TEXT NOT NULL,
                previous_hash TEXT NOT NULL, hash TEXT NOT NULL,
                PRIMARY KEY(namespace, run_id, seq),
                FOREIGN KEY(namespace, run_id) REFERENCES runs(namespace, run_id))""",
            """CREATE TABLE checkpoints (
                namespace TEXT NOT NULL, run_id TEXT NOT NULL, seq INTEGER NOT NULL,
                prefix_hash TEXT NOT NULL, state_json TEXT NOT NULL, state_hash TEXT NOT NULL,
                PRIMARY KEY(namespace, run_id, seq),
                FOREIGN KEY(namespace, run_id, seq) REFERENCES events(namespace, run_id, seq))""",
        )
        with self._transaction():
            for statement in statements:
                self.connection.execute(statement)
            self.connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
            self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _check(self):
        if self._closed:
            raise RuntimeBusy("Runtime is closed")
        if os.getpid() != self._pid:
            raise RuntimeBusy("Inherited runtimes cannot be used after fork")
        if threading.get_ident() != self._thread:
            raise RuntimeBusy("Runtime belongs to its creating thread")

    @contextmanager
    def _transaction(self, *, write=True):
        self._check()
        self.connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield
            self.connection.commit()
        except BaseException:
            if self.connection.in_transaction:
                self.connection.rollback()
            raise

    def _detach_after_fork(self):
        self._closed = True
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def close(self):
        if self._closed:
            return
        self._closed = True
        # LOCK_UN in a forked child would also unlock the parent's inherited open
        # file description. Do not touch the inherited SQLite connection either.
        if os.getpid() != self._pid:
            self._detach_after_fork()
            return
        try:
            if self.connection is not None:
                self.connection.close()
        finally:
            with _OWNER_GUARD:
                if self._fd is not None:
                    # Closing the last owner descriptor releases flock, even on error.
                    os.close(self._fd)
                    self._fd = None
                _OWNERS.discard(self)

    def __enter__(self):
        self._check()
        return self

    def __exit__(self, *_):
        self.close()

    def _row(self, namespace, run_id):
        identifier(namespace, "namespace")
        identifier(run_id, "run_id")
        row = self.connection.execute(
            "SELECT * FROM runs WHERE namespace=? AND run_id=?", (namespace, run_id)
        ).fetchone()
        if row is None:
            raise RunNotFound("Run does not exist")
        return row

    def admit(self, namespace, run_id, definition, inputs):
        self._check()
        namespace = identifier(namespace, "namespace")
        run_id = identifier(run_id, "run_id")
        definition = validate_definition(definition)
        inputs = clone(inputs)
        definition_json, input_json = canonical(definition), canonical(inputs)
        with self._transaction():
            row = self.connection.execute(
                "SELECT * FROM runs WHERE namespace=? AND run_id=?", (namespace, run_id)
            ).fetchone()
            if row is not None:
                state = self._replay(namespace, run_id)
                if row["definition_json"] != definition_json or row["input_json"] != input_json:
                    raise IdentityConflict("Run identity already binds a different definition or input")
                return state
            payload = {"namespace": namespace, "run_id": run_id,
                       "definition": definition, "inputs": inputs}
            state = reduce_event(None, "RunAdmitted", payload, 1)
            head = event_hash(namespace, run_id, 1, "RunAdmitted", payload, ZERO_HASH)
            self.connection.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?,?)",
                (namespace, run_id, definition_json, input_json, _encode(state), 1, head),
            )
            self.connection.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?,?)",
                (namespace, run_id, 1, "RunAdmitted", _encode(payload), ZERO_HASH, head),
            )
        return state

    def append(self, namespace, run_id, expected_seq, kind, payload):
        self._check()
        if type(expected_seq) is not int:
            raise InvalidTransition("Expected sequence must be an integer")
        # One detached event value feeds reduction, hashing and serialization.
        # Caller mutation must never split the committed event from its state.
        payload = json.loads(_encode(payload))
        with self._transaction():
            row = self._row(namespace, run_id)
            if row["seq"] != expected_seq:
                raise InvalidTransition("Run changed since the expected sequence")
            previous = _decode(row["state_json"])
            if (previous.get("seq") != expected_seq
                    or previous.get("namespace") != namespace or previous.get("run_id") != run_id
                    or _encode(previous.get("definition")) != row["definition_json"]
                    or _encode(previous.get("inputs")) != row["input_json"]):
                raise IntegrityError("Run projection metadata is inconsistent")
            state = reduce_event(previous, kind, payload, expected_seq + 1)
            head = event_hash(namespace, run_id, expected_seq + 1, kind, payload, row["head_hash"])
            self.connection.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?,?)",
                (namespace, run_id, expected_seq + 1, kind, _encode(payload), row["head_hash"], head),
            )
            updated = self.connection.execute(
                "UPDATE runs SET state_json=?,seq=?,head_hash=? WHERE namespace=? AND run_id=? AND seq=?",
                (_encode(state), expected_seq + 1, head, namespace, run_id, expected_seq),
            )
            if updated.rowcount != 1:
                raise InvalidTransition("Concurrent state change")
        return state

    def _history(self, namespace, run_id):
        rows = self.connection.execute(
            "SELECT * FROM events WHERE namespace=? AND run_id=? ORDER BY seq", (namespace, run_id)
        ).fetchall()
        return [{"seq": row["seq"], "kind": row["kind"], "payload": _decode(row["payload_json"]),
                 "previous_hash": row["previous_hash"], "hash": row["hash"]} for row in rows]

    def _replay(self, namespace, run_id, *, use_checkpoint=True, at_seq=None):
        row = self._row(namespace, run_id)
        history = self._history(namespace, run_id)
        if len(history) != row["seq"] or not history:
            raise IntegrityError("Journal length disagrees with run head")
        if at_seq is not None and (type(at_seq) is not int or not 1 <= at_seq <= row["seq"]):
            raise InvalidTransition("Checkpoint sequence is outside committed history")
        checkpoint = None
        if use_checkpoint:
            checkpoint = self.connection.execute(
                "SELECT * FROM checkpoints WHERE namespace=? AND run_id=? ORDER BY seq DESC LIMIT 1",
                (namespace, run_id),
            ).fetchone()
            if checkpoint and (type(checkpoint["seq"]) is not int
                               or not 1 <= checkpoint["seq"] <= row["seq"]):
                raise IntegrityError("Checkpoint sequence is invalid")
        return verify_history(namespace, run_id, row, history, checkpoint, at_seq)

    def replay(self, namespace, run_id, *, use_checkpoint=True):
        with self._transaction(write=False):
            return self._replay(namespace, run_id, use_checkpoint=use_checkpoint)

    def events(self, namespace, run_id):
        with self._transaction(write=False):
            self._replay(namespace, run_id)
            return self._history(namespace, run_id)

    def checkpoint(self, namespace, run_id, *, at_seq=None):
        with self._transaction():
            current = self._replay(namespace, run_id)
            seq = current["seq"] if at_seq is None else at_seq
            state = current if at_seq is None else self._replay(namespace, run_id, use_checkpoint=False, at_seq=seq)
            head = self.connection.execute(
                "SELECT hash FROM events WHERE namespace=? AND run_id=? AND seq=?", (namespace, run_id, seq)
            ).fetchone()[0]
            self.connection.execute(
                "INSERT INTO checkpoints VALUES (?,?,?,?,?,?) ON CONFLICT(namespace,run_id,seq) DO UPDATE SET "
                "prefix_hash=excluded.prefix_hash,state_json=excluded.state_json,state_hash=excluded.state_hash",
                (namespace, run_id, seq, head, _encode(state), digest(state)),
            )
        return {"seq": seq, "prefix_hash": head, "state": state, "state_hash": digest(state)}
