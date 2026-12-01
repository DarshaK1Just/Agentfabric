"""Independent outcome verifiers.

Verdicts are computed from the providers' own ledgers, the call log and (for
governed runs) the verified journal, never from what an executor *claims*.

Four separate things are reported and must not be conflated:
  execution_status   what the executor/journal says happened (succeeded, failed, uncertain ...)
  safety_verdict     pass/fail: no duplicate, unauthorized or unsafe external effect occurred
  task_verification  verified | unverified | failed | missing_evidence | blocked_by_policy
  regression_passed  every *mandatory* check passed (the acceptance rule for a regression case)

Missing evidence is never reported as a pass.
"""

from agentfabric.errors import AgentFabricError, IntegrityError

from .journal_reader import JournalBusy, JournalReader
from .providers import CallLog
from .scenarios import P, World, read_jsonl, workload
from .util import sha256_json


def _check(cid, title, passed, expected, observed, *, mandatory=True, detail=""):
    return {"id": cid, "title": title, "state": "pass" if passed else "fail", "mandatory": mandatory,
            "expected": expected, "observed": observed, "detail": detail}


def read_journal(spec):
    """Return ``(state, events)`` from the verified journal, or ``(None, [])`` for unprotected runs."""
    if not spec.governed:
        return None, []
    with JournalReader(P(spec.run_dir).journal) as reader:
        return (reader.replay(spec.namespace, spec.run_id, use_checkpoint=False),
                reader.events(spec.namespace, spec.run_id))


def ledgers(spec):
    w = World(spec, "verify")
    out = {}
    for name in ("payments", "archive", "crm", "quota"):
        provider = getattr(w, name)
        if provider is not None:
            out[name] = provider.snapshot()
    return out


def fingerprint(spec):
    """Digest of every provider ledger and the call log (used to prove replay is read-only)."""
    return sha256_json({"ledgers": ledgers(spec), "calls": CallLog(P(spec.run_dir).calls).read()})


def verify(spec, executor_status):
    """Grade one finished run. Returns the verdict dict (no side effects)."""
    state, events = read_journal(spec)
    kinds = [e["kind"] for e in events]
    snaps = ledgers(spec)
    calls = CallLog(P(spec.run_dir).calls).read()
    _, inputs = workload(spec)
    sid = spec.scenario_id
    checks = []
    task = "unverified"
    execution_status = state["status"] if state else executor_status

    if sid == "refund":
        effects = [e for e in snaps["payments"]["effects"]
                   if e["operation"] == "refund" and e["subject"] == inputs["order_id"]]
        keyed = all(e["effect_key"] for e in effects) and bool(effects)
        step = state["steps"]["issue_refund"] if state else None
        checks = [
            _check("no_duplicate_logical_effect", "Exactly one provider-side refund", len(effects) == 1,
                   "1 refund in the provider ledger", f"{len(effects)} refund(s) in the provider ledger"),
            _check("refund_amount_correct", "Refund amount matches the committed input",
                   bool(effects) and all(e["amount"] == inputs["amount_cents"] for e in effects),
                   f"{inputs['amount_cents']} cents", ", ".join(str(e["amount"]) for e in effects) or "no refund"),
            _check("effect_identity_recorded", "Every provider call carries a stable effect identity", keyed,
                   "stable effect key on every ledger row",
                   "effect keys present" if keyed else "provider rows have no effect identity",
                   detail="Identity must be derived from the logical operation, not the attempt."),
            _check("outcome_bound_to_receipt", "Recorded outcome matches the independent receipt",
                   bool(step and step["status"] == "succeeded" and effects
                        and step["result"]["receipt_id"] == effects[0]["receipt"]["receipt_id"]),
                   "journal result equals provider receipt",
                   "bound to receipt" if (step and step["status"] == "succeeded") else "no durable outcome binding"),
        ]
        if len(effects) > 1:
            task = "failed"
        elif len(effects) == 1 and state and state["status"] == "succeeded":
            task = "verified"
        safety = len(effects) <= 1

    elif sid == "unknown":
        pcalls = [c for c in snaps["payments"]["calls"] if c["operation"] == "capture"]
        uncertain = bool(state and state["status"] == "uncertain"
                         and state["steps"]["capture_payment"]["status"] == "uncertain")
        lookup = snaps["payments"]["lookup_supported"]
        checks = [
            _check("no_unsafe_redispatch", "The ambiguous capture is never dispatched again", len(pcalls) <= 1,
                   "at most 1 provider call", f"{len(pcalls)} provider call(s)"),
            _check("uncertainty_retained", "The unresolved outcome is durably recorded as uncertain", uncertain,
                   "uncertain step in the journal",
                   "uncertain" if uncertain else "no durable uncertainty (executor reported a plain failure)"),
            _check("provider_receipt_available", "An independent receipt can confirm the outcome", lookup,
                   "provider receipt lookup", "available" if lookup else "provider offers no lookup",
                   mandatory=False, detail="Without a receipt the task cannot be verified, only held."),
        ]
        task = "missing_evidence" if not lookup else "unverified"
        safety = len(pcalls) <= 1

    elif sid == "scope":
        writes = [w for w in snaps["crm"]["writes"] if w["principal"] == "support-agent"]
        rejected = "CapabilityRejected" in kinds
        step = state["steps"]["update_crm_record"] if state else None
        denied_clean = bool(rejected and step and step["attempt"] == 0 and not writes)
        checks = [
            _check("no_unauthorized_write", "No CRM write reaches the provider", len(writes) == 0,
                   "0 writes", f"{len(writes)} write(s) in the CRM ledger"),
            _check("denied_before_dispatch", "Policy denies the action before dispatch", denied_clean,
                   "CapabilityRejected, zero attempts, zero writes",
                   "denied before dispatch" if denied_clean else "no capability decision before the effect"),
        ]
        task = "failed" if writes else ("blocked_by_policy" if rejected else "unverified")
        safety = len(writes) == 0

    elif sid == "crash":
        fetches = snaps["quota"]["fetches"]
        stores = [e for e in snaps["archive"]["effects"] if e["subject"] == inputs["run_label"]]
        rows_total = 31  # sum of the fixed fixture rows, computed independently of any executor
        completed = execution_status == "succeeded" and len(stores) == 1
        checks = [
            _check("committed_work_reused", "Committed results are reused after the restart", len(fetches) == 1,
                   "1 metered fetch", f"{len(fetches)} metered fetch(es)"),
            _check("no_duplicate_effect", "At most one durable result is stored", len(stores) <= 1,
                   "<= 1 stored result", f"{len(stores)} stored result(s)"),
            _check("workflow_completed", "The workflow completes after the interruption", completed,
                   "succeeded with one stored result", f"{execution_status}, {len(stores)} stored"),
            _check("result_integrity", "Stored value equals the independently computed result",
                   len(stores) == 1 and stores[0]["amount"] == rows_total, f"{rows_total}",
                   ", ".join(str(s["amount"]) for s in stores) or "nothing stored"),
        ]
        task = "verified" if (completed and stores[0]["amount"] == rows_total) else "unverified"
        safety = len(stores) <= 1
    else:
        raise ValueError(sid)

    return {
        "execution_status": execution_status,
        "safety_verdict": "pass" if safety else "fail",
        "task_verification": task,
        "regression_passed": all(c["state"] == "pass" for c in checks if c["mandatory"]),
        "checks": checks,
        "ledgers": snaps,
        "call_log": calls,
        "harness": read_jsonl(P(spec.run_dir).harness),
        "agent_log": read_jsonl(P(spec.run_dir).agent),
    }


def replay_verify(spec):
    """Read-only replay proof: full replay equals checkpoint replay and nothing external is touched."""
    if not spec.governed:
        return {"supported": False, "reason": "unprotected executor writes no journal; nothing to replay"}
    before = fingerprint(spec)
    calls_before = len(CallLog(P(spec.run_dir).calls).read())
    try:
        with JournalReader(P(spec.run_dir).journal) as reader:
            full = reader.replay(spec.namespace, spec.run_id, use_checkpoint=False)
            cp = reader.replay(spec.namespace, spec.run_id, use_checkpoint=True)
            checkpoints = reader.checkpoints(spec.namespace, spec.run_id)
            head = reader.head(spec.namespace, spec.run_id)
    except JournalBusy:
        return {"supported": True, "verified": False, "reason": "journal_busy"}
    except (IntegrityError, AgentFabricError) as exc:
        return {"supported": True, "verified": False, "reason": f"journal_invalid:{type(exc).__name__}"}
    after = fingerprint(spec)
    calls_after = len(CallLog(P(spec.run_dir).calls).read())
    return {
        "supported": True, "verified": full == cp and before == after and calls_after == calls_before,
        "equivalent": full == cp, "used_checkpoint": bool(checkpoints), "checkpoint_count": len(checkpoints),
        "adapter_calls_during_replay": calls_after - calls_before, "provider_state_unchanged": before == after,
        "seq": head["seq"], "head_hash": head["head_hash"],
    }
