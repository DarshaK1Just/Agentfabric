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

from .db import for_update, tx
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


def view(row):
    return {"id": row["id"], "op_id": row["op_id"], "status": row["status"], "tool": row["tool"], "provider": row["provider"],
            "environment": row["environment"], "request_digest": row["request_digest"],
            "idempotency_key": row["idempotency_key"], "job_id": row["job_id"], "lease_epoch": row["lease_epoch"],
            "attempts": row["attempts"], "stale_completion": bool(row["stale_completion"]),
            "receipt": json.loads(row["receipt_json"]) if row["receipt_json"] else None,
            "resolution": json.loads(row["resolution_json"]) if row["resolution_json"] else None,
            "created_at": row["created_at"], "completed_at": row["completed_at"]}


def _validate(op_id, tool, provider, environment, args):
    if not OP_ID.match(op_id or ""):
        raise DispatchError("invalid_op_id", "op_id must be a stable logical operation id (8-128 safe characters)", 422)
    if not TOOL.match(tool or "") or not PROVIDER.match(provider or ""):
        raise DispatchError("invalid_tool", "invalid tool or provider name", 422)
    if environment not in ENVIRONMENTS:
        raise DispatchError("invalid_environment", f"environment must be one of {', '.join(ENVIRONMENTS)}", 422)
    if not isinstance(args, dict):
        raise DispatchError("invalid_args", "args must be an object", 422)


def _redeem_authorization(conn, workspace_id, authorization_id, tool, environment, args):
    """Single-use, atomic with the intent. Same checks as an action-request redemption, minus the requester-key rule:
    the job's lease, not an API key, is what binds the executor here."""
    row = conn.execute("SELECT * FROM action_requests WHERE id=? AND workspace_id=?" + for_update(conn),
                       (authorization_id or "", workspace_id)).fetchone()
    if row is None:
        raise DispatchError("authorization_not_found", "authorization not found", 403)
    if row["status"] not in ("allowed", "approved"):
        raise DispatchError("not_authorized", f"the authorization is {row['status']}", 403)
    if row["expires_at"] is not None and row["expires_at"] <= now_iso():
        raise DispatchError("authorization_expired", "the authorization expired", 403)
    if (row["tool"], row["environment"]) != (tool, environment) or row["args_digest"] != sha256_json(args):
        raise DispatchError("authorization_mismatch", "the authorization was granted for different arguments, tool or environment", 403)
    changed = conn.execute("UPDATE action_requests SET status='consumed', consumed_at=? WHERE id=? AND status IN ('allowed','approved')",
                           (now_iso(), authorization_id)).rowcount
    if not changed:
        raise DispatchError("already_consumed", "the authorization was already used", 409)


def begin(conn, workspace_id, *, op_id, job_id, worker_id, lease_epoch, tool, provider, environment, args, authorization_id):
    """Decide whether the caller may dispatch. Returns ``{"decision": "dispatch"|"replay", "intent": row}``.

    Raises DispatchError for refusals the caller must not work around (unresolved effect, mismatch, unauthorized) and
    StaleLease / JobCancelled when the job is no longer the caller's to run."""
    _validate(op_id, tool, provider, environment, args)
    digest = request_digest(tool, provider, environment, args)
    with tx(conn, row=True, key="effect:" + workspace_id + ":" + op_id):
        job = conn.execute("SELECT cancel_requested_at, workspace_id FROM jobs WHERE " + _owned_sql(conn) + for_update(conn),
                           (job_id, worker_id, lease_epoch)).fetchone()
        if job is None or job["workspace_id"] != workspace_id:
            raise StaleLease(job_id)  # not the owner, wrong epoch, expired by the database clock, or another tenant's job
        if job["cancel_requested_at"]:
            raise JobCancelled(job_id)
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
            _redeem_authorization(conn, workspace_id, authorization_id, tool, environment, args)
            conn.execute("UPDATE effect_intents SET status='intent', attempts=attempts+1, job_id=?, lease_epoch=?, worker_id=?, "
                         "stale_completion=0, receipt_json=NULL, completed_at=NULL, updated_at=? WHERE id=?",
                         (job_id, lease_epoch, worker_id, now_iso(), existing["id"]))
            intent_id = existing["id"]
        else:
            _redeem_authorization(conn, workspace_id, authorization_id, tool, environment, args)
            intent_id = new_id("eff")
            stamp = now_iso()
            conn.execute(
                "INSERT INTO effect_intents(id,workspace_id,op_id,job_id,worker_id,lease_epoch,tool,provider,environment,"
                "request_digest,idempotency_key,authorization_id,status,attempts,stale_completion,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'intent',1,0,?,?)",
                (intent_id, workspace_id, op_id, job_id, worker_id, lease_epoch, tool, provider, environment, digest,
                 idempotency_key(workspace_id, op_id), authorization_id, stamp, stamp))
    return {"decision": "dispatch", "intent": conn.execute("SELECT * FROM effect_intents WHERE id=?", (intent_id,)).fetchone()}


def complete(conn, workspace_id, intent_id, outcome, receipt, *, worker_id, lease_epoch):
    """Record what actually happened. Always recorded (an effect that happened must not be lost because the lease was);
    flagged ``stale_completion`` when the caller no longer owned the job. Only the attempt's own epoch may complete it."""
    if outcome not in OUTCOMES:
        raise DispatchError("invalid_outcome", f"outcome must be one of {', '.join(OUTCOMES)}", 422)
    text = json.dumps(receipt, sort_keys=True) if receipt is not None else None
    if text is not None and len(text) > MAX_RECEIPT_BYTES:
        raise DispatchError("receipt_too_large", "the receipt is too large", 422)
    with tx(conn, row=True):
        row = conn.execute("SELECT * FROM effect_intents WHERE id=? AND workspace_id=?" + for_update(conn), (intent_id, workspace_id)).fetchone()
        if row is None:
            raise DispatchError("not_found", "effect intent not found", 404)
        if row["worker_id"] != worker_id or row["lease_epoch"] != lease_epoch:
            raise DispatchError("not_the_dispatcher", "only the attempt that began this dispatch may complete it", 403)
        if row["status"] != "intent":
            if row["status"] == outcome and row["receipt_json"] == text:
                return row  # an exact retry of a lost completion response
            raise DispatchError("already_completed", f"the effect is already {row['status']}", 409)
        owned = conn.execute("SELECT 1 FROM jobs WHERE " + _owned_sql(conn), (row["job_id"], worker_id, lease_epoch)).fetchone() is not None
        conn.execute("UPDATE effect_intents SET status=?, receipt_json=?, stale_completion=?, completed_at=?, updated_at=? WHERE id=?",
                     (outcome, text, 0 if owned else 1, now_iso(), now_iso(), intent_id))
    return conn.execute("SELECT * FROM effect_intents WHERE id=?", (intent_id,)).fetchone()


def independent_check(providers, provider, key):
    """What the provider's own durable record says, read directly. ``applied`` is None when the provider cannot be asked
    (then absence is NOT evidence of anything)."""
    adapter = (providers or {}).get(provider)
    if adapter is None or getattr(adapter, "kind", None) != "ledger":
        return {"source": "provider_lookup", "applied": None, "reason": "provider_cannot_be_queried_by_idempotency_key"}
    got = adapter.list("effect", {"effect_key": key})
    if got["status"] != "ok":
        return {"source": "provider_lookup", "applied": None, "reason": got["reason"]}
    return {"source": "provider_lookup", "applied": bool(got["data"]), "matches": len(got["data"])}


def resolve(conn, principal, intent_id, outcome, evidence, note, providers):
    """An authorised, attributed decision about an UNRESOLVED effect. Cross-checked against the provider when it can be
    asked; a decision the provider contradicts is refused. Never available for an effect that already has an outcome."""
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
        resolution = {"provenance": "provider_verified" if check["applied"] is not None else "operator_attested",
                      "outcome": outcome, "evidence": evidence, "evidence_digest": sha256_json(evidence), "note": note,
                      "independent_check": check, "actor_key_id": principal.key_id, "at": now_iso()}
        conn.execute("UPDATE effect_intents SET status=?, resolution_json=?, completed_at=?, updated_at=? WHERE id=?",
                     ("succeeded" if outcome == "applied" else "not_applied", json.dumps(resolution, sort_keys=True),
                      now_iso(), now_iso(), intent_id))
    return conn.execute("SELECT * FROM effect_intents WHERE id=?", (intent_id,)).fetchone()


def run_effect(conn, workspace_id, *, op_id, job, tool, provider, environment, args, authorization_id, call):
    """Convenience wrapper for Python executors: begin -> call(idempotency_key) -> complete.

    ``call`` returns a receipt dict (success) or raises. ``DefiniteFailure`` means the provider positively refused (nothing
    applied); any other exception, including a timeout, is recorded ``uncertain`` because the request may have landed."""
    began = begin(conn, workspace_id, op_id=op_id, job_id=job["id"], worker_id=job["lease_owner"], lease_epoch=job["lease_epoch"],
                  tool=tool, provider=provider, environment=environment, args=args, authorization_id=authorization_id)
    intent = began["intent"]
    if began["decision"] == "replay":
        return (json.loads(intent["receipt_json"]) if intent["receipt_json"] else None), intent
    try:
        receipt = call(intent["idempotency_key"])
    except DefiniteFailure as exc:
        done = complete(conn, workspace_id, intent["id"], "failed", {"error": str(exc)[:300]},
                        worker_id=job["lease_owner"], lease_epoch=job["lease_epoch"])
        raise exc
    except Exception as exc:
        complete(conn, workspace_id, intent["id"], "uncertain", {"error_type": type(exc).__name__},
                 worker_id=job["lease_owner"], lease_epoch=job["lease_epoch"])
        raise
    done = complete(conn, workspace_id, intent["id"], "succeeded", receipt, worker_id=job["lease_owner"], lease_epoch=job["lease_epoch"])
    return receipt, done


class DefiniteFailure(Exception):
    """The provider positively refused the request; the effect was not applied."""
