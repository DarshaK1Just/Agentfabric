"""Durable, revision-bound evidence with integrity re-verification on every read."""

import json
from pathlib import Path

from agentfabric.errors import AgentFabricError

from .artifacts import ArtifactCorrupt, ArtifactMissing, ArtifactUnsafe
from .journal_reader import JournalBusy, JournalReader
from .scenarios import P, Spec
from .util import now_iso, sha256_json
from .verify import ledgers
from .providers import CallLog

SCHEMA = "agentfabric.evidence/1"


def spec_from_row(conn, row):
    """The run's files on THIS host: rebuilt from the sealed bundle when needed (never from another host's path)."""
    files = getattr(conn, "files", None)
    return Spec(row["id"], row["scenario_id"], row["revision"],
                files.ensure_local(row) if files is not None else Path(row["run_dir"]))


def build_payload(row, spec, verdict, replay):
    journal = None
    if spec.governed:
        with JournalReader(P(spec.run_dir).journal) as reader:
            events = reader.events(spec.namespace, spec.run_id)
            head = reader.head(spec.namespace, spec.run_id)
        journal = {"namespace": spec.namespace, "run_id": spec.run_id, "seq": head["seq"],
                   "head_hash": head["head_hash"], "events": events}
    return {
        "schema": SCHEMA,
        "run": {"id": row["id"], "scenario_id": row["scenario_id"], "role": row["role"],
                "revision": row["revision"], "policy": row["policy"], "policy_hash": row["policy_hash"],
                "fixture_version": row["fixture_version"], "runtime_identity": row["runtime_identity"],
                "provenance": row["provenance"]},
        "verdict": {k: verdict[k] for k in ("execution_status", "safety_verdict", "task_verification",
                                              "regression_passed")},
        "checks": verdict["checks"], "ledgers": verdict["ledgers"], "call_log": verdict["call_log"],
        "harness": verdict["harness"], "agent_log": verdict["agent_log"],
        "journal": journal, "replay": replay,
    }


def store(conn, run_id, payload):
    digest = sha256_json(payload)
    conn.execute("INSERT INTO evidence(run_id,payload_json,digest,created_at) VALUES (?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
                 "payload_json=excluded.payload_json, digest=excluded.digest, created_at=excluded.created_at",
                 (run_id, json.dumps(payload, sort_keys=True), digest, now_iso()))
    return digest


def load(conn, run_id):
    row = conn.execute("SELECT payload_json,digest FROM evidence WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        return None, None
    return json.loads(row["payload_json"]), row["digest"]


def check_integrity(conn, run_row):
    """Return ``(ok, problems)``. Re-derives every claim from the authoritative sources."""
    problems = []
    payload, stored_digest = load(conn, run_row["id"])
    if payload is None:
        return False, ["evidence_missing"]
    if sha256_json(payload) != stored_digest:
        problems.append("evidence_digest_mismatch")
    if run_row["evidence_digest"] != stored_digest:
        problems.append("run_digest_mismatch")
    try:
        spec = spec_from_row(conn, run_row)
    except ArtifactMissing:
        return False, problems + ["artifact_missing"]
    except (ArtifactCorrupt, ArtifactUnsafe):
        return False, problems + ["artifact_corrupt"]
    if not spec.run_dir.exists():
        problems.append("run_dir_missing")
        return False, problems
    if payload["run"]["policy_hash"] != run_row["policy_hash"] or payload["run"]["revision"] != run_row["revision"]:
        problems.append("revision_binding_mismatch")
    if spec.governed:
        try:
            with JournalReader(P(spec.run_dir).journal) as reader:
                events = reader.events(spec.namespace, spec.run_id)
                head = reader.head(spec.namespace, spec.run_id)
            journal = payload["journal"] or {}
            if journal.get("head_hash") != head["head_hash"] or journal.get("events") != events:
                problems.append("journal_drift")
        except JournalBusy:
            problems.append("journal_busy")
        except (AgentFabricError, FileNotFoundError):
            problems.append("journal_invalid")
    try:
        if payload["ledgers"] != ledgers(spec) or payload["call_log"] != CallLog(P(spec.run_dir).calls).read():
            problems.append("provider_ledger_drift")
    except Exception:
        problems.append("provider_ledger_unreadable")
    return (not problems), problems
