"""Audited manual reconciliation of uncertain effects (native governed runs).

A run is ``uncertain`` when an effect may or may not have happened and the runtime refuses to guess. A person with the
``reconcile`` permission can record what they established, with named evidence. Three rules keep this honest:

  * It is an OVERLAY. The run's sealed journal and evidence are never modified, so the original uncertainty stays
    verifiable. The reconciliation is a separate, attributed record whose provenance is ``operator_attested``.
  * It is cross-checked against the provider's own durable ledger. Attesting an outcome the ledger contradicts is
    refused (409); this is how "never infer remote absence from a timeout" is enforced for operator input too.
  * One reconciliation per effect, attributed to a key, with the evidence digest, and audited without the evidence body.
"""
import json

from . import evidence as ev
from .db import tx
from .util import new_id, now_iso, sha256_json
from .verify import ledgers, read_journal


class ReconcileError(ValueError):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def uncertain_effects(spec):
    state, _ = read_journal(spec)
    if state is None:
        return []
    return [{"step_id": sid, "effect_key": rec["effect_key"], "attempt": rec["attempt"]}
            for sid, rec in state["steps"].items() if rec["status"] == "uncertain" and rec.get("effect_key")]


def independent_check(spec, effect_key):
    """What the providers' own ledgers say about this effect, read directly (never via the runtime)."""
    applied_in = [name for name, snap in ledgers(spec).items() if any(e.get("effect_key") == effect_key for e in snap["effects"])]
    return {"source": "provider_ledger", "applied": bool(applied_in), "ledgers_with_effect": applied_in}


def reconcile(conn, principal, run_row, step_id, outcome, evidence, note):
    if "reconcile" not in principal.permissions:
        raise ReconcileError("forbidden", "This key lacks the reconcile permission", 403)
    if outcome not in ("applied", "not_applied"):
        raise ReconcileError("invalid_outcome", "outcome must be applied or not_applied", 422)
    if (not isinstance(evidence, dict) or set(evidence) != {"source", "reference"}
            or any(not isinstance(v, str) or not v.strip() or len(v) > 300 for v in evidence.values())):
        raise ReconcileError("invalid_evidence", "evidence is {source, reference}: non-blank strings of at most 300 characters", 422)
    if run_row["completed_at"] is None or not run_row["journal_path"]:
        raise ReconcileError("not_reconcilable", "Only finished governed runs have a journal to reconcile")
    spec = ev.spec_from_row(conn, run_row)
    pending = {u["step_id"]: u for u in uncertain_effects(spec)}
    if step_id not in pending:
        raise ReconcileError("not_uncertain", "That step has no uncertain effect")
    target = pending[step_id]
    if conn.execute("SELECT 1 FROM reconciliations WHERE run_id=? AND step_id=? AND effect_key=?",
                    (run_row["id"], step_id, target["effect_key"])).fetchone():
        raise ReconcileError("already_reconciled", "This effect was already reconciled")
    check = independent_check(spec, target["effect_key"])
    if check["applied"] != (outcome == "applied"):
        raise ReconcileError("contradicts_provider_evidence",
                             f"The provider's ledger shows the effect {'was' if check['applied'] else 'was not'} applied; "
                             "the attested outcome contradicts it and was not recorded")
    rid = new_id("rec")
    with tx(conn):
        conn.execute("INSERT INTO reconciliations(id,workspace_id,run_id,step_id,effect_key,outcome,evidence_json,note,independent_json,"
                     "actor_key_id,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (rid, run_row["workspace_id"], run_row["id"], step_id, target["effect_key"], outcome,
                      json.dumps(evidence, sort_keys=True), note, json.dumps(check, sort_keys=True), principal.key_id, now_iso()))
    return conn.execute("SELECT * FROM reconciliations WHERE id=?", (rid,)).fetchone()


def view(row):
    evidence = json.loads(row["evidence_json"])
    return {"id": row["id"], "run_id": row["run_id"], "step_id": row["step_id"], "effect_key": row["effect_key"],
            "outcome": row["outcome"], "provenance": "operator_attested", "evidence": evidence,
            "evidence_digest": sha256_json(evidence), "note": row["note"], "independent_check": json.loads(row["independent_json"]),
            "actor_key_id": row["actor_key_id"], "created_at": row["created_at"]}
