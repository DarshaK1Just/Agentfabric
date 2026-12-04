"""The mediated effect-dispatch contract: one reusable gate between "an agent wants an external effect" and the provider.

Any executor (the Python worker, a future Go runner, an SDK wrapper) that performs an external effect on behalf of a job
calls ``begin`` first, performs the provider call ONLY if told to, then calls ``complete``. All state lives in the
transactional database; nothing here depends on logging, demo adapters or files on one host.

``begin`` is ONE transaction that, atomically:
  * re-validates the job's lease and epoch against the DATABASE clock (the job row is locked for the transaction);
  * refuses if cancellation was requested;
  * redeems a single-use authorization (an allowed/approved action request) for exactly these arguments, tool,
    environment and workspace, and only then
  * commits the durable effect INTENT, bound to an immutable request digest and a stable logical operation id.
The provider is called after the intent is durable, with the intent's deterministic idempotency key.

Identity: every attempt of a logical operation has its own immutable ``attempt_id`` (with its authorization, policy identity,
worker, lease epoch and optional runner incarnation). ``complete`` is accepted only for the CURRENT attempt; a late report from an
earlier attempt is kept in the attempt history and can only make the operation MORE uncertain, never settle it.

Honest limits (these are properties of the world, not bugs):
  * Fencing cannot retract anything. Authorization and lease are checked when ``begin`` commits. If the lease expires
    afterwards, the provider call may still happen; the intent is already durable, ``complete`` records the real outcome
    flagged ``stale_completion``, and the new owner can never redispatch it.
  * Exactly-once across arbitrary providers is NOT promised. We promise: never a second automatic dispatch of a logical
    operation whose first outcome is unknown, a stable idempotency key so providers that honour one can deduplicate,
    and reconciliation from independent provider evidence.
  * An intent that never receives ``complete`` stays ``intent`` forever (no timeout inference). It blocks redispatch until
    it is reconciled from provider evidence or by an authorised, attributed operator decision.
"""
import hashlib
import json
import re

from .db import epoch_sql, for_update, tx
from .jobs import JobCancelled, StaleLease, _owned_sql
from .util import new_id, now_iso, sha256_json

OP_ID = re.compile(r"^[A-Za-z0-9_.:\-]{8,128}$")
TOOL = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-]{0,63}$")
PROVIDER = re.compile(r"^[a-z][a-z0-9_\-]{0,47}$")
ENVIRONMENTS = ("development", "staging", "production")
OUTCOMES = ("succeeded", "failed", "uncertain")
MAX_RECEIPT_BYTES = 16384


class DispatchError(ValueError):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def request_digest(tool, provider, environment, args):
    return sha256_json({"tool": tool, "provider": provider, "environment": environment, "args": args})


def idempotency_key(workspace_id, op_id):
    """Stable for the logical operation, so every retry of it presents the SAME key to the provider."""
    return hashlib.sha256(f"agentfabric.effect/1|{workspace_id}|{op_id}".encode()).hexdigest()[:40]


def view(row, attempts=None):
    out = {"id": row["id"], "op_id": row["op_id"], "status": row["status"], "tool": row["tool"], "provider": row["provider"],
           "environment": row["environment"], "request_digest": row["request_digest"],
           "idempotency_key": row["idempotency_key"], "job_id": row["job_id"], "lease_epoch": row["lease_epoch"],
           "attempts": row["attempts"], "attempt_id": row["current_attempt_id"], "review_required": bool(row["review_required"]),
           "stale_completion": bool(row["stale_completion"]),
           "receipt": json.loads(row["receipt_json"]) if row["receipt_json"] else None,
           "resolution": json.loads(row["resolution_json"]) if row["resolution_json"] else None,
           "created_at": row["created_at"], "completed_at": row["completed_at"]}
    if attempts is not None:
        out["attempt_history"] = [{"id": a["id"], "attempt_no": a["attempt_no"], "status": a["status"], "worker_id": a["worker_id"],
                                   "lease_epoch": a["lease_epoch"], "authorization_id": a["authorization_id"],
                                   "policy_digest": a["policy_digest"], "rule_id": a["rule_id"], "requested_by": a["requested_by"],
                                   "stale_completion": bool(a["stale_completion"]), "late_completion": bool(a["late_completion"]),
                                   "started_at": a["started_at"], "completed_at": a["completed_at"]} for a in attempts]
    return out


def attempts_of(conn, intent_id):
    return conn.execute("SELECT * FROM effect_attempts WHERE intent_id=? ORDER BY attempt_no", (intent_id,)).fetchall()


def _validate(op_id, tool, provider, environment, args):
    if not OP_ID.match(op_id or ""):
        raise DispatchError("invalid_op_id", "op_id must be a stable logical operation id (8-128 safe characters)", 422)
    if not TOOL.match(tool or "") or not PROVIDER.match(provider or ""):
        raise DispatchError("invalid_tool", "invalid tool or provider name", 422)
    if environment not in ENVIRONMENTS:
        raise DispatchError("invalid_environment", f"environment must be one of {', '.join(ENVIRONMENTS)}", 422)
    if not isinstance(args, dict):
        raise DispatchError("invalid_args", "args must be an object", 422)


def _redeem_authorization(conn, workspace_id, authorization_id, job_id, tool, provider, environment, args):
    """Single-use and atomic with the attempt. The authorization must have been requested FOR this job (``execution_ref``)
    and this provider, for exactly this tool, environment and arguments, in this workspace. An authorization that names no job
    or no provider is refused: it could be replayed against any of them. Returns the facts recorded on the attempt."""
    row = conn.execute("SELECT * FROM action_requests WHERE id=? AND workspace_id=?" + for_update(conn),
                       (authorization_id or "", workspace_id)).fetchone()
    if row is None:
        raise DispatchError("authorization_not_found", "authorization not found", 403)
    if row["status"] not in ("allowed", "approved"):
        raise DispatchError("not_authorized", f"the authorization is {row['status']}", 403)
    if row["expires_at"] is not None and row["expires_at"] <= now_iso():
        raise DispatchError("authorization_expired", "the authorization expired", 403)
    if not row["execution_ref"] or not row["provider"]:
        raise DispatchError("authorization_not_bound", "the authorization is not bound to a job and a provider; request it with "
                            "execution_ref=<job id> and provider=<provider>", 403)
    if (row["execution_ref"], row["provider"]) != (job_id, provider):
        raise DispatchError("authorization_mismatch", "the authorization was granted for a different job or provider", 403)
    if (row["tool"], row["environment"]) != (tool, environment) or row["args_digest"] != sha256_json(args):
        raise DispatchError("authorization_mismatch", "the authorization was granted for different arguments, tool or environment", 403)
    changed = conn.execute("UPDATE action_requests SET status='consumed', consumed_at=? WHERE id=? AND status IN ('allowed','approved')",
                           (now_iso(), authorization_id)).rowcount
    if not changed:
        raise DispatchError("already_consumed", "the authorization was already used", 409)
    policy = conn.execute("SELECT digest FROM action_policies WHERE id=?", (row["policy_id"],)).fetchone()
    return {"policy_digest": policy["digest"] if policy else row["policy_digest"], "rule_id": row["rule_id"], "requested_by": row["requested_by"]}


def _new_attempt(conn, intent_id, attempt_no, job_id, worker_id, lease_epoch, incarnation, authorization_id, facts):
    attempt_id = new_id("att")
    conn.execute("INSERT INTO effect_attempts(id,intent_id,attempt_no,job_id,worker_id,lease_epoch,incarnation,authorization_id,"
                 "policy_digest,rule_id,requested_by,status,stale_completion,late_completion,started_at) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?,'intent',0,0,?)",
                 (attempt_id, intent_id, attempt_no, job_id, worker_id, lease_epoch, incarnation, authorization_id,
                  facts["policy_digest"], facts["rule_id"], facts["requested_by"], now_iso()))
    return attempt_id


def begin(conn, workspace_id, *, op_id, job_id, worker_id, lease_epoch, tool, provider, environment, args, authorization_id,
          incarnation=None):
    """Decide whether the caller may dispatch. Returns ``{"decision": "dispatch"|"replay", "intent": row}``.

    Raises DispatchError for refusals the caller must not work around (unresolved effect, mismatch, unauthorized, deadline) and
    StaleLease / JobCancelled when the job is no longer the caller's to run."""
    _validate(op_id, tool, provider, environment, args)
    digest = request_digest(tool, provider, environment, args)
    with tx(conn, row=True, key="effect:" + workspace_id + ":" + op_id):
        job = conn.execute("SELECT cancel_requested_at, workspace_id, deadline_ts FROM jobs WHERE " + _owned_sql(conn) + for_update(conn),
                           (job_id, worker_id, lease_epoch)).fetchone()
        if job is None or job["workspace_id"] != workspace_id:
            raise StaleLease(job_id)  # not the owner, wrong epoch, expired by the database clock, or another tenant's job
        if job["cancel_requested_at"]:
            raise JobCancelled(job_id)
        if job["deadline_ts"] is not None and conn.execute(f"SELECT {epoch_sql(conn)} > ?", (job["deadline_ts"],)).fetchone()[0]:
            raise DispatchError("deadline_exceeded", "the job's immutable execution deadline has passed; do not dispatch", 409)
        existing = conn.execute("SELECT * FROM effect_intents WHERE workspace_id=? AND op_id=?" + for_update(conn),
                                (workspace_id, op_id)).fetchone()
        if existing is not None:
            if existing["request_digest"] != digest:
                raise DispatchError("request_mismatch", "this operation id was already used for a different request", 409)
            if existing["status"] == "succeeded":
                return {"decision": "replay", "intent": existing}
            if existing["status"] in ("intent", "uncertain"):
                raise DispatchError("unresolved_effect",
                                    "an earlier attempt of this operation has an unknown outcome; reconcile it before dispatching again", 409)
            # failed (definite non-application) or not_applied (reconciled): a new attempt of the SAME operation may proceed
            facts = _redeem_authorization(conn, workspace_id, authorization_id, job_id, tool, provider, environment, args)
            attempt_id = _new_attempt(conn, existing["id"], existing["attempts"] + 1, job_id, worker_id, lease_epoch, incarnation,
                                      authorization_id, facts)
            conn.execute("UPDATE effect_intents SET status='intent', attempts=attempts+1, job_id=?, lease_epoch=?, worker_id=?, "
                         "current_attempt_id=?, stale_completion=0, receipt_json=NULL, completed_at=NULL, updated_at=? WHERE id=?",
                         (job_id, lease_epoch, worker_id, attempt_id, now_iso(), existing["id"]))
            intent_id = existing["id"]
        else:
            facts = _redeem_authorization(conn, workspace_id, authorization_id, job_id, tool, provider, environment, args)
            intent_id = new_id("eff")
            stamp = now_iso()
            conn.execute(
                "INSERT INTO effect_intents(id,workspace_id,op_id,job_id,worker_id,lease_epoch,tool,provider,environment,"
                "request_digest,idempotency_key,authorization_id,status,attempts,stale_completion,review_required,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'intent',1,0,0,?,?)",
                (intent_id, workspace_id, op_id, job_id, worker_id, lease_epoch, tool, provider, environment, digest,
                 idempotency_key(workspace_id, op_id), authorization_id, stamp, stamp))
            attempt_id = _new_attempt(conn, intent_id, 1, job_id, worker_id, lease_epoch, incarnation, authorization_id, facts)
            conn.execute("UPDATE effect_intents SET current_attempt_id=? WHERE id=?", (attempt_id, intent_id))
    return {"decision": "dispatch", "intent": conn.execute("SELECT * FROM effect_intents WHERE id=?", (intent_id,)).fetchone()}


def complete(conn, workspace_id, intent_id, outcome, receipt, *, job_id, worker_id, lease_epoch, attempt_id, incarnation=None):
    """Record what actually happened for ONE attempt.

    * The current attempt, from the worker/epoch (and incarnation, if one was given) that began it: recorded, flagged
      ``stale_completion`` when the lease was lost meanwhile.
    * An EARLIER attempt (a delayed report): kept in the attempt history and flagged ``late_completion``. It never settles
      the operation. A report that the effect happened (or may have) turns an unsettled operation ``uncertain`` and marks a
      settled one ``review_required``, because two attempts may both have reached the provider."""
    if outcome not in OUTCOMES:
        raise DispatchError("invalid_outcome", f"outcome must be one of {', '.join(OUTCOMES)}", 422)
    text = json.dumps(receipt, sort_keys=True) if receipt is not None else None
    if text is not None and len(text) > MAX_RECEIPT_BYTES:
        raise DispatchError("receipt_too_large", "the receipt is too large", 422)
    with tx(conn, row=True):
        row = conn.execute("SELECT * FROM effect_intents WHERE id=? AND workspace_id=?" + for_update(conn), (intent_id, workspace_id)).fetchone()
        if row is None:
            raise DispatchError("not_found", "effect intent not found", 404)
        # The attempt identity is mandatory: there is no "whichever attempt is current" fallback that a delayed report could use.
        attempt = conn.execute("SELECT * FROM effect_attempts WHERE intent_id=? AND id=?" + for_update(conn),
                               (intent_id, attempt_id or "")).fetchone()
        if attempt is None:
            raise DispatchError("unknown_attempt", "no such attempt of this operation", 404)
        # The authenticated job must be the job that OWNS this attempt. Worker id, epoch and incarnation are not unique across jobs, so a
        # valid token for one job must never complete another job's attempt (same answer as any other wrong-dispatcher case).
        if attempt["job_id"] != job_id or attempt["worker_id"] != worker_id or attempt["lease_epoch"] != lease_epoch or (
                attempt["incarnation"] is not None and attempt["incarnation"] != incarnation):
            raise DispatchError("not_the_dispatcher", "only the attempt that began this dispatch may complete it", 403)
        owned = conn.execute("SELECT 1 FROM jobs WHERE " + _owned_sql(conn), (attempt["job_id"], worker_id, lease_epoch)).fetchone() is not None
        stamp = now_iso()
        if attempt["id"] != row["current_attempt_id"]:  # a delayed report from a superseded attempt
            if attempt["status"] != "intent":
                if attempt["status"] == outcome and attempt["receipt_json"] == text:
                    return row
                if outcome == "failed" or attempt["status"] in ("succeeded",):
                    raise DispatchError("already_completed", f"that attempt is already {attempt['status']}", 409)
                # The attempt reported a definite failure (or uncertainty) and now claims the effect happened: a contradiction.
                # The original record stays; the operation is marked uncertain / for review below.
                conn.execute("UPDATE effect_attempts SET late_completion=1 WHERE id=?", (attempt["id"],))
            else:
                conn.execute("UPDATE effect_attempts SET status=?, receipt_json=?, stale_completion=?, late_completion=1, completed_at=? WHERE id=?",
                             (outcome, text, 0 if owned else 1, stamp, attempt["id"]))
            if outcome in ("succeeded", "uncertain"):
                if row["status"] in ("intent", "failed", "not_applied"):
                    conn.execute("UPDATE effect_intents SET status='uncertain', review_required=1, updated_at=? WHERE id=?", (stamp, intent_id))
                else:
                    conn.execute("UPDATE effect_intents SET review_required=1, updated_at=? WHERE id=?", (stamp, intent_id))
            return conn.execute("SELECT * FROM effect_intents WHERE id=?", (intent_id,)).fetchone()
        if row["status"] != "intent":
            if row["status"] == outcome and row["receipt_json"] == text:
                return row  # an exact retry of a lost completion response
            raise DispatchError("already_completed", f"the effect is already {row['status']}", 409)
        conn.execute("UPDATE effect_attempts SET status=?, receipt_json=?, stale_completion=?, completed_at=? WHERE id=?",
                     (outcome, text, 0 if owned else 1, stamp, attempt["id"]))
        conn.execute("UPDATE effect_intents SET status=?, receipt_json=?, stale_completion=?, completed_at=?, updated_at=? WHERE id=?",
                     (outcome, text, 0 if owned else 1, stamp, stamp, intent_id))
    return conn.execute("SELECT * FROM effect_intents WHERE id=?", (intent_id,)).fetchone()


def independent_check(providers, provider, key):
    """What the provider's own durable record says, read directly.

    ``applied`` is True when the record shows the effect. It is False ONLY when the provider declares that its lookup is
    conclusive about absence (``absence_conclusive``: synchronous, indexed by the idempotency key). Otherwise absence yields
    ``None``: a missing receipt is not evidence of non-application (delayed commits, eventually consistent reads, lookups that
    cannot be queried by key)."""
    adapter = (providers or {}).get(provider)
    if adapter is None or getattr(adapter, "kind", None) != "ledger":
        return {"source": "provider_lookup", "applied": None, "reason": "provider_cannot_be_queried_by_idempotency_key"}
    got = adapter.list("effect", {"effect_key": key})
    if got["status"] != "ok":
        return {"source": "provider_lookup", "applied": None, "reason": got["reason"]}
    if got["data"]:
        return {"source": "provider_lookup", "applied": True, "matches": len(got["data"])}
    proves = getattr(adapter, "proves_non_application", None)
    if callable(proves) and proves(key) is True:
        # The provider itself guarantees this key can never commit (e.g. a tombstone its write path honours).
        return {"source": "provider_lookup", "applied": False, "conclusive": True, "non_application_proven": True}
    # Mere absence, even from a synchronous ledger, is NOT proof: a request already on the wire may still commit.
    return {"source": "provider_lookup", "applied": None, "reason": "absence_is_not_proof_of_non_application"}


def resolve(conn, principal, intent_id, outcome, evidence, note, providers, quiescence_s=300.0, risk_acceptance=None):
    """An authorised, attributed decision about an UNRESOLVED effect.

    ``applied`` needs the provider not to contradict it. ``not_applied`` is the dangerous direction and is refused unless
    (1) the dispatching attempt can no longer be running (its job lease is gone or the job finished), (2) at least
    ``quiescence_s`` seconds have passed since that attempt began (a request already on the wire may still commit; beyond the
    window that risk is NOT covered and is documented), and (3) the provider does not show the effect.

    Those are PRECONDITIONS, not authorization: lease expiry, a missing receipt and elapsed time never allow a redispatch by
    themselves. ``not_applied`` (which reopens the operation for another attempt) additionally needs ONE of
      * conclusive provider evidence of non-application: the provider can PROVE that this key can no longer commit (a
        tombstone / voided key that its own write path honours) -> ``provider_verified``; or
      * an explicit risk acceptance by a key holding ``accept_risk`` (a restricted permission, separate from ``reconcile``):
        a recorded statement accepting that a duplicate effect is still possible -> ``risk_accepted``, audited with its actor.
    Without either, the operation stays unresolved and nothing is dispatched."""
    if "reconcile" not in principal.permissions:
        raise DispatchError("forbidden", "this key lacks the reconcile permission", 403)
    if outcome not in ("applied", "not_applied"):
        raise DispatchError("invalid_outcome", "outcome must be applied or not_applied", 422)
    if (not isinstance(evidence, dict) or set(evidence) != {"source", "reference"}
            or any(not isinstance(v, str) or not v.strip() or len(v) > 300 for v in evidence.values())):
        raise DispatchError("invalid_evidence", "evidence is {source, reference}: non-blank strings of at most 300 characters", 422)
    with tx(conn, row=True):
        row = conn.execute("SELECT * FROM effect_intents WHERE id=? AND workspace_id=?" + for_update(conn),
                           (intent_id, principal.workspace_id)).fetchone()
        if row is None:
            raise DispatchError("not_found", "effect intent not found", 404)
        if row["status"] not in ("intent", "uncertain"):
            raise DispatchError("not_unresolved", f"the effect is already {row['status']}", 409)
        check = independent_check(providers, row["provider"], row["idempotency_key"])
        if check["applied"] is not None and check["applied"] != (outcome == "applied"):
            raise DispatchError("contradicts_provider_evidence",
                                f"the provider's own record shows the effect {'was' if check['applied'] else 'was not'} applied", 409)
        if outcome == "not_applied":
            attempt = conn.execute("SELECT * FROM effect_attempts WHERE id=?", (row["current_attempt_id"],)).fetchone()
            if conn.execute("SELECT 1 FROM jobs WHERE " + _owned_sql(conn), (attempt["job_id"], attempt["worker_id"], attempt["lease_epoch"])).fetchone():
                raise DispatchError("request_may_be_in_flight", "the dispatching attempt still owns its job; its request may still reach the provider", 409)
            age = conn.execute(f"SELECT {epoch_sql(conn)}").fetchone()[0] - _epoch_of(attempt["started_at"])
            # A zero window is an explicit policy choice: the attempt may have started in
            # the current clock tick (or on a slightly skewed API host). It must not turn
            # into an accidental wait because the database clock reads a fraction earlier.
            if quiescence_s > 0 and age < quiescence_s:
                raise DispatchError("quiescence_window_open", f"the attempt began {age:.0f}s ago; a request already sent may still commit "
                                    f"(wait {quiescence_s - age:.0f}s more)", 409)
        provenance = "provider_verified" if check["applied"] is not None else "operator_attested"
        risk = None
        if outcome == "not_applied":
            proof = check.get("non_application_proven") is True
            if proof:
                provenance = "provider_verified"
            else:
                if (not isinstance(risk_acceptance, dict) or set(risk_acceptance) != {"statement", "accepts"}
                        or risk_acceptance.get("accepts") != "duplicate_effect_possible"
                        or not isinstance(risk_acceptance.get("statement"), str) or len(risk_acceptance["statement"].strip()) < 20):
                    raise DispatchError("risk_decision_required",
                                        "no conclusive provider evidence that this request can no longer commit: reopening the operation needs an "
                                        "explicit risk acceptance {statement (>=20 chars), accepts: 'duplicate_effect_possible'} from a key "
                                        "holding accept_risk", 409)
                if "accept_risk" not in principal.permissions:
                    raise DispatchError("forbidden", "this key lacks the accept_risk permission", 403)
                provenance = "risk_accepted"
                risk = {"statement": risk_acceptance["statement"].strip(), "accepts": "duplicate_effect_possible",
                        "accepted_by": principal.key_id, "accepted_at": now_iso()}
        resolution = {"provenance": provenance,
                      "outcome": outcome, "evidence": evidence, "evidence_digest": sha256_json(evidence), "note": note,
                      "independent_check": check, "quiescence_s": quiescence_s, "actor_key_id": principal.key_id, "at": now_iso(),
                      **({"risk_acceptance": risk} if risk else {})}
        conn.execute("UPDATE effect_intents SET status=?, resolution_json=?, completed_at=?, updated_at=? WHERE id=?",
                     ("succeeded" if outcome == "applied" else "not_applied", json.dumps(resolution, sort_keys=True),
                      now_iso(), now_iso(), intent_id))
    return conn.execute("SELECT * FROM effect_intents WHERE id=?", (intent_id,)).fetchone()


def _epoch_of(iso):
    from datetime import datetime
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def run_effect(conn, workspace_id, *, op_id, job, tool, provider, environment, args, authorization_id, call):
    """Convenience wrapper for Python executors: begin -> call(idempotency_key) -> complete.

    ``call`` returns a receipt dict (success) or raises. ``DefiniteFailure`` means the provider positively refused (nothing
    applied); any other exception, including a timeout, is recorded ``uncertain`` because the request may have landed."""
    began = begin(conn, workspace_id, op_id=op_id, job_id=job["id"], worker_id=job["lease_owner"], lease_epoch=job["lease_epoch"],
                  tool=tool, provider=provider, environment=environment, args=args, authorization_id=authorization_id)
    intent = began["intent"]
    if began["decision"] == "replay":
        return (json.loads(intent["receipt_json"]) if intent["receipt_json"] else None), intent
    owner = dict(job_id=job["id"], worker_id=job["lease_owner"], lease_epoch=job["lease_epoch"], attempt_id=intent["current_attempt_id"])
    try:
        receipt = call(intent["idempotency_key"])
    except DefiniteFailure as exc:
        complete(conn, workspace_id, intent["id"], "failed", {"error": str(exc)[:300]}, **owner)
        raise
    except Exception as exc:
        complete(conn, workspace_id, intent["id"], "uncertain", {"error_type": type(exc).__name__}, **owner)
        raise
    return receipt, complete(conn, workspace_id, intent["id"], "succeeded", receipt, **owner)


class DefiniteFailure(Exception):
    """The provider positively refused the request; the effect was not applied."""
