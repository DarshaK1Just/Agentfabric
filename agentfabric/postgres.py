"""Fenced PostgreSQL journal for pure workflows and opt-in local synthetic receipts."""
import os
import threading
import uuid

import psycopg
from psycopg.rows import dict_row

from .codec import canonical, clone, identifier, validate_definition
from .errors import (IdentityConflict, IntegrityError, InvalidTransition, RunNotFound,
                     RuntimeBusy, ValidationError)
from .runtime import TERMINAL
from .state import reduce_event
from .storage import ZERO_HASH, _decode, _encode, event_hash, verify_history


class PostgresStore:
    supports_effect_resolution = False

    @staticmethod
    def initialize(dsn):
        """Explicit provisioning into a fresh schema. Existing schema fails closed."""
        with psycopg.connect(dsn) as conn:
            conn.execute("CREATE SCHEMA af_public_pure_v1")
            conn.execute("""CREATE TABLE af_public_pure_v1.runs (
                namespace text NOT NULL, run_id text NOT NULL, definition_json text NOT NULL,
                input_json text NOT NULL, state_json text NOT NULL, seq bigint NOT NULL,
                head_hash text NOT NULL, done boolean NOT NULL DEFAULT false, owner uuid,
                fence bigint NOT NULL DEFAULT 0, expires_at timestamptz,
                requires_effect boolean NOT NULL DEFAULT false,
                held boolean NOT NULL DEFAULT false,
                admitted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                PRIMARY KEY(namespace, run_id))""")
            conn.execute("""CREATE TABLE af_public_pure_v1.events (
                namespace text NOT NULL, run_id text NOT NULL, seq bigint NOT NULL,
                kind text NOT NULL, payload_json text NOT NULL, previous_hash text NOT NULL,
                hash text NOT NULL, PRIMARY KEY(namespace, run_id, seq),
                FOREIGN KEY(namespace, run_id) REFERENCES af_public_pure_v1.runs)""")

    def __init__(self, dsn, *, synthetic_effects=False):
        if type(synthetic_effects) is not bool:
            raise ValidationError("synthetic_effects must be boolean")
        self._synthetic_effects = synthetic_effects
        self._pid = os.getpid()
        self._thread = threading.get_ident()
        self._closed = False
        self._owner = uuid.uuid4()
        self._lease = None
        self._db = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
        self._db.isolation_level = psycopg.IsolationLevel.READ_COMMITTED

    def _check(self):
        if self._closed or self._pid != os.getpid() or self._thread != threading.get_ident():
            raise RuntimeBusy("Use a fresh PostgreSQL connection in this process and thread")

    def close(self):
        if not self._closed and self._pid == os.getpid():
            self._check()
            self._db.close()
        self._closed = True

    def claim(self, namespace, run_id, seconds):
        """Claim this named run. Each connection owns at most one active worker handle."""
        key = self._key(namespace, run_id)
        claimed = self._claim(*key, seconds)
        return claimed[2] if claimed else None

    def claim_next(self, namespace, seconds):
        """Claim one eligible run in this namespace and return (namespace, run_id, fence)."""
        return self._claim(identifier(namespace, "namespace"), None, seconds)

    def _claim(self, namespace, run_id, seconds):
        self._check()
        if type(seconds) is not int or not 1 <= seconds <= 86400:
            raise ValidationError("Lease duration must be 1 through 86400 seconds")
        previous = self._lease or (None, None, None)
        # Named requests wait for their specific row as before. Selection can
        # instead move on to another row while a concurrent claimant commits.
        lock = "FOR UPDATE" if run_id is not None else "FOR UPDATE SKIP LOCKED"
        with self._db.transaction():
            row = self._db.execute(f"""WITH candidate AS (
                    SELECT namespace, run_id FROM af_public_pure_v1.runs
                    WHERE namespace=%s AND (%s::text IS NULL OR run_id=%s)
                    AND NOT held AND (NOT requires_effect OR %s)
                    AND NOT done AND (expires_at IS NULL OR expires_at <= clock_timestamp())
                    AND NOT EXISTS (
                        SELECT 1 FROM af_public_pure_v1.runs AS prior
                        WHERE prior.namespace=%s AND prior.run_id=%s AND prior.fence=%s
                        AND prior.owner=%s AND NOT prior.done AND NOT prior.held
                        AND prior.expires_at > clock_timestamp()
                    )
                    ORDER BY COALESCE(expires_at, admitted_at), run_id COLLATE "C"
                    LIMIT 1 {lock}
                )
                UPDATE af_public_pure_v1.runs AS r SET owner=%s, fence=r.fence+1,
                    expires_at=clock_timestamp() + %s * interval '1 second'
                FROM candidate WHERE (r.namespace,r.run_id)=(candidate.namespace,candidate.run_id)
                RETURNING r.namespace, r.run_id, r.fence""",
                (namespace, run_id, run_id, self._synthetic_effects, *previous, self._owner, self._owner, seconds)).fetchone()
            if row is None:
                return None
            # Validate the selected markers before publishing the lease. An
            # inconsistent candidate rolls back its fence increment as well.
            self._load((row["namespace"], row["run_id"]))
        self._lease = (row["namespace"], row["run_id"], row["fence"])
        return self._lease

    @staticmethod
    def _key(namespace, run_id):
        return identifier(namespace, "namespace"), identifier(run_id, "run ID")

    def _load(self, key):
        # All journal writers first acquire the same run-row lock. This shared
        # lock keeps the projection and subsequent event read at one boundary.
        row = self._db.execute("""SELECT * FROM af_public_pure_v1.runs
            WHERE namespace=%s AND run_id=%s FOR SHARE""", key).fetchone()
        if row is None:
            raise RunNotFound("Run does not exist")
        history = self._db.execute("""SELECT seq, kind, payload_json, previous_hash, hash
            FROM af_public_pure_v1.events WHERE namespace=%s AND run_id=%s ORDER BY seq""",
            key).fetchall()
        for event in history:
            event["payload"] = _decode(event.pop("payload_json"))
        state = verify_history(*key, row, history)
        requires_effect = self._requires_effect(state["definition"])
        if (row["done"] != (state["status"] in TERMINAL)
                or row["held"] != (state["status"] == "uncertain")
                or row["requires_effect"] != requires_effect):
            raise IntegrityError("Scheduling state disagrees with journal")
        return row, history, state

    @staticmethod
    def _requires_effect(definition):
        effects = [step for step in definition["steps"] if step["kind"] == "effect"]
        if any((step["tool"], step["version"]) != ("local-receipt", "1") for step in effects):
            raise ValidationError("Only pure steps and the synthetic local-receipt v1 effect are supported")
        return bool(effects)

    def _event(self, key, seq, kind, payload, prev, head):
        self._db.execute("INSERT INTO af_public_pure_v1.events VALUES (%s,%s,%s,%s,%s,%s,%s)",
                         (*key, seq, kind, _encode(payload), prev, head))

    def admit(self, namespace, run_id, definition, inputs):
        self._check()
        key = self._key(namespace, run_id)
        definition = validate_definition(definition)
        requires_effect = self._requires_effect(definition)
        if requires_effect and not self._synthetic_effects:
            raise ValidationError("PostgreSQL slice only admits pure workflows")
        inputs = clone(inputs)
        identity = canonical(definition), canonical(inputs)
        payload = dict(namespace=namespace, run_id=run_id, definition=definition, inputs=inputs)
        state = reduce_event(None, "RunAdmitted", payload, 1)
        head = event_hash(*key, 1, "RunAdmitted", payload, ZERO_HASH)
        with self._db.transaction():
            inserted = self._db.execute("""INSERT INTO af_public_pure_v1.runs
                (namespace,run_id,definition_json,input_json,state_json,seq,head_hash,requires_effect)
                VALUES (%s,%s,%s,%s,%s,1,%s,%s) ON CONFLICT (namespace,run_id) DO NOTHING""",
                (*key, *identity, _encode(state), head, requires_effect))
            if inserted.rowcount:
                self._event(key, 1, "RunAdmitted", payload, ZERO_HASH, head)
            else:
                row, _, state = self._load(key)
                if (row["definition_json"], row["input_json"]) != identity:
                    raise IdentityConflict("Run identity already binds a different definition or input")
        return state

    def append(self, namespace, run_id, expected_seq, kind, payload):
        self._check()
        key = self._key(namespace, run_id)
        if kind == "EffectResolved":
            raise InvalidTransition("PostgreSQL effect resolution is unavailable")
        if self._lease is None or self._lease[:2] != key:
            raise RuntimeBusy("Claim this run before execution")
        if type(expected_seq) is not int:
            raise InvalidTransition("Expected sequence must be an integer")
        payload = _decode(_encode(payload))
        with self._db.transaction():
            locked = self._db.execute("""SELECT seq FROM af_public_pure_v1.runs
                WHERE namespace=%s AND run_id=%s AND owner=%s AND fence=%s
                AND expires_at > clock_timestamp() FOR UPDATE""",
                (*key, self._owner, self._lease[2])).fetchone()
            if locked is None:
                raise RuntimeBusy("Stale PostgreSQL lease")
            if locked["seq"] != expected_seq:
                raise InvalidTransition("Run changed since the expected sequence")
            row, _, previous = self._load(key)
            if row["held"]:
                raise InvalidTransition("Uncertain effects are parked")
            seq = expected_seq + 1
            state = reduce_event(previous, kind, payload, seq)
            head = event_hash(*key, seq, kind, payload, row["head_hash"])
            self._event(key, seq, kind, payload, row["head_hash"], head)
            updated = self._db.execute("""UPDATE af_public_pure_v1.runs
                SET state_json=%s,seq=%s,head_hash=%s,done=%s,held=%s WHERE namespace=%s AND run_id=%s
                AND seq=%s AND owner=%s AND fence=%s AND expires_at > clock_timestamp()""",
                (_encode(state), seq, head, state["status"] in TERMINAL, state["status"] == "uncertain", *key,
                 expected_seq, self._owner, self._lease[2]))
            if updated.rowcount != 1:
                raise RuntimeBusy("Lease expired during journal append")
        return state

    def replay(self, namespace, run_id, *, use_checkpoint=True):
        self._check()
        with self._db.transaction():
            return self._load(self._key(namespace, run_id))[2]

    def events(self, namespace, run_id):
        self._check()
        with self._db.transaction():
            return self._load(self._key(namespace, run_id))[1]

    def checkpoint(self, namespace, run_id, *, at_seq=None):
        raise ValidationError("PostgreSQL checkpoints are outside the pure slice")
