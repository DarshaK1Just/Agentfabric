"""Persistence and orchestration for verification contracts (Phase D)."""
import json
import re

from . import contracts as C
from .db import tx
from .incidents import load_events
from .ingest import chain_ok
from .util import new_id, now_iso, sha256_json

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}$")


def register(conn, workspace_id, name, spec):
    if not NAME.match(name or ""):
        raise C.ContractError("invalid_name", "Name must be 1-64 letters, digits, spaces, dots, dashes or underscores")
    C.validate_contract(spec)
    dig = C.digest(spec)
    with tx(conn):
        same = conn.execute("SELECT * FROM contracts WHERE workspace_id=? AND digest=?", (workspace_id, dig)).fetchone()
        if same is not None:
            return same, False
        version = conn.execute("SELECT COALESCE(MAX(version),0) FROM contracts WHERE workspace_id=? AND name=?",
                               (workspace_id, name)).fetchone()[0] + 1
        cid = new_id("ctr")
        conn.execute("INSERT INTO contracts(id,workspace_id,name,version,spec_json,digest,created_at) VALUES (?,?,?,?,?,?,?)",
                     (cid, workspace_id, name, version, json.dumps(spec, sort_keys=True), dig, now_iso()))
    return conn.execute("SELECT * FROM contracts WHERE id=?", (cid,)).fetchone(), True


def view(row, with_spec=True):
    out = {"id": row["id"], "name": row["name"], "version": row["version"], "digest": row["digest"],
           "created_at": row["created_at"], "immutable": True}
    if with_spec:
        out["spec"] = json.loads(row["spec_json"])
    return out


def get(conn, workspace_id, contract_id):
    row = conn.execute("SELECT * FROM contracts WHERE id=? AND workspace_id=?", (contract_id, workspace_id)).fetchone()
    if row is None:
        raise C.ContractError("not_found", "Contract not found")
    return row


def execution_row(conn, workspace_id, execution_id):
    row = conn.execute("SELECT * FROM external_executions WHERE id=? AND workspace_id=?", (execution_id, workspace_id)).fetchone()
    if row is None:
        raise C.ContractError("not_found", "Execution not found")
    return row


def evaluate_execution(conn, workspace_id, contract_row, execution_id, providers):
    """Evaluate and record. Evaluation never writes to a provider and never changes the execution."""
    execution = execution_row(conn, workspace_id, execution_id)
    spec = json.loads(contract_row["spec_json"])
    if execution["status"] == "running":
        raise C.ContractError("execution_not_finished", "The execution has not finished; evaluate after execution_finished")
    events = load_events(conn, execution["id"])
    from . import actions
    control = actions.for_execution(conn, workspace_id, [execution["external_id"], execution["id"]])
    bundle = C.build_bundle(execution, events, chain_ok=chain_ok(conn, execution["id"]), control_plane=control)
    result = C.evaluate(spec, bundle, providers)
    result["contract"] = {"id": contract_row["id"], "name": contract_row["name"], "version": contract_row["version"],
                          "digest": contract_row["digest"]}
    result["execution"] = {"id": execution["id"], "agent": execution["agent"], "revision": execution["revision"],
                           "external_id": execution["external_id"], "event_count": execution["event_count"],
                           "head_hash": execution["head_hash"], "commitment_version": execution["commitment_version"]}
    evidence = sha256_json({"contract": contract_row["digest"], "bundle": result["evidence"]["bundle_digest"],
                            "reads": result["provider_reads"]})
    result["evidence"]["digest"] = evidence
    eid = new_id("cev")
    digest = result_digest(workspace_id, contract_row["digest"], execution["id"], execution["revision"], result)
    with tx(conn):
        conn.execute("INSERT INTO contract_evaluations(id,workspace_id,contract_id,contract_digest,execution_id,agent_revision,"
                     "verdict,result_json,evidence_digest,created_at,result_digest,digest_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,2)",
                     (eid, workspace_id, contract_row["id"], contract_row["digest"], execution["id"], execution["revision"],
                      result["verdict"], json.dumps(result), evidence, now_iso(), digest))
    return evaluation_view(conn.execute("SELECT * FROM contract_evaluations WHERE id=?", (eid,)).fetchone())


def result_digest(workspace_id, contract_digest, execution_id, agent_revision, result):
    """Versioned commitment (agentfabric.evaluation/2) to the COMPLETE stored result: every assertion with its status,
    expected/observed values and reasons, the verdict, the contract and execution identities (including the telemetry chain
    head the verdict was computed from) and the provider evidence read. Nothing the verdict depends on sits outside it."""
    return sha256_json({"schema": "agentfabric.evaluation/2", "workspace": workspace_id, "contract_digest": contract_digest,
                        "execution_id": execution_id, "agent_revision": agent_revision, "result": result})


def evaluation_intact(row):
    """True only for a version-2 evaluation whose stored result, verdict and identities still match its digest.
    Version-1 rows (digest over the contract, bundle and provider reads only) cannot vouch for their verdict: never intact."""
    if row["digest_version"] != 2 or not row["result_digest"]:
        return False
    result = json.loads(row["result_json"])
    if row["verdict"] != result.get("verdict"):
        return False
    return result_digest(row["workspace_id"], row["contract_digest"], row["execution_id"], row["agent_revision"], result) == row["result_digest"]


def evaluation_view(row):
    result = json.loads(row["result_json"])
    return {"id": row["id"], "contract_id": row["contract_id"], "execution_id": row["execution_id"],
            "agent_revision": row["agent_revision"], "verdict": row["verdict"], "created_at": row["created_at"],
            "evidence_digest": row["evidence_digest"], "evidence_intact": evaluation_intact(row),
            "result_digest": row["result_digest"], "digest_version": row["digest_version"], "result": result}


def paired_trials(conn, workspace_id, contract_row, baseline_ids, candidate_ids, providers, min_pairs=3):
    if len(baseline_ids) != len(candidate_ids) or not baseline_ids or len(baseline_ids) > 25:
        raise C.ContractError("invalid_pairs", "Provide equal-length baseline and candidate lists (1 to 25 executions each)")
    pairs, outcomes = [], []
    for base, cand in zip(baseline_ids, candidate_ids):
        b = evaluate_execution(conn, workspace_id, contract_row, base, providers)
        c = evaluate_execution(conn, workspace_id, contract_row, cand, providers)
        outcome = C.pair_outcome(b["result"], c["result"])
        outcomes.append(outcome)
        pairs.append({"baseline_evaluation": b["id"], "candidate_evaluation": c["id"], "outcome": outcome,
                      "baseline_verdict": b["verdict"], "candidate_verdict": c["verdict"]})
    return {"contract_id": contract_row["id"], "pairs": pairs, "summary": C.summarize_pairs(outcomes, min_pairs)}
