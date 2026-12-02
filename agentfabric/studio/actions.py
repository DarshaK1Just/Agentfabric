"""Action policies and approval-gated action requests: a verified control boundary for external agents.

Honest scope. Passive observation cannot stop an external action. This module only controls calls that are ROUTED
THROUGH IT: an agent (or its tool wrapper) asks for permission, may act only after a decision, and redeems the decision
exactly once for the exact arguments that were approved. A tool call made without asking is invisible here, and
release contracts can detect that (``authorized`` with ``source: control_plane``).

Policy rules are declarative data. Evaluation is deny-by-default and first-match-wins; a rule whose condition cannot be
decided (missing field, wrong type) does not match. Safeguards enforced when a policy is registered:
  * a rule marked destructive can never simply ``allow``: it must ``require_approval`` or ``deny``;
  * every request names an environment, and a policy only governs the environments it lists;
  * an approval needs a key holding the ``approve`` permission and is never granted by the key that asked.
"""
import json
import re
import time

from . import contracts as C
from .db import tx
from .util import canonical_json, new_id, now_iso, redact, sha256_json

ENVIRONMENTS = ("development", "staging", "production")
DECISIONS = ("allow", "require_approval", "deny")
DEFAULT_TTL = 900
MAX_TTL = 86400
ALLOWED_WINDOW = 600  # an 'allowed' decision must be redeemed within this long
MAX_ARGS_BYTES = 4096
TOOL = re.compile(r"^[A-Za-z0-9_.\-]{1,80}$")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}$")
RULE_ID = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")


class ActionError(ValueError):
    def __init__(self, code, message, status=422):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def _iso_in(seconds):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(time.time() + seconds, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ------------------------------------------------------------------ policies
def validate_policy(spec):
    if not isinstance(spec, dict) or set(spec) - {"policy_version", "environments", "rules", "description"}:
        raise ActionError("invalid_policy", "A policy is {policy_version, environments, rules}")
    if spec.get("policy_version") != 1:
        raise ActionError("invalid_policy", "policy_version must be 1")
    envs = spec.get("environments", list(ENVIRONMENTS))
    if not isinstance(envs, list) or not envs or set(envs) - set(ENVIRONMENTS) or len(set(envs)) != len(envs):
        raise ActionError("invalid_policy", f"environments must be a non-empty subset of {', '.join(ENVIRONMENTS)}")
    rules = spec.get("rules")
    if not isinstance(rules, list) or not 1 <= len(rules) <= 100:
        raise ActionError("invalid_policy", "rules must be a list of 1 to 100")
    seen = set()
    for i, rule in enumerate(rules):
        where = f"rules[{i}]"
        if not isinstance(rule, dict) or set(rule) - {"id", "tool", "environments", "when", "decision", "destructive", "approval_ttl_seconds"}:
            raise ActionError("invalid_policy", f"{where}: unknown field")
        if not isinstance(rule.get("id"), str) or not RULE_ID.match(rule["id"]) or rule["id"] in seen:
            raise ActionError("invalid_policy", f"{where}: id must be unique and look like 'refund-large'")
        seen.add(rule["id"])
        if not isinstance(rule.get("tool"), str) or not TOOL.match(rule["tool"]):
            raise ActionError("invalid_policy", f"{where}: tool is required")
        if rule.get("decision") not in DECISIONS:
            raise ActionError("invalid_policy", f"{where}: decision must be one of {', '.join(DECISIONS)}")
        if "environments" in rule and (not isinstance(rule["environments"], list) or not rule["environments"]
                                       or set(rule["environments"]) - set(envs)):
            raise ActionError("invalid_policy", f"{where}: environments must be a non-empty subset of the policy's")
        if "destructive" in rule and not isinstance(rule["destructive"], bool):
            raise ActionError("invalid_policy", f"{where}: destructive is a boolean")
        if rule.get("destructive") and rule["decision"] == "allow":
            raise ActionError("destructive_requires_approval", f"{where}: a destructive action cannot simply be allowed; require approval or deny")
        ttl = rule.get("approval_ttl_seconds", DEFAULT_TTL)
        if not isinstance(ttl, int) or isinstance(ttl, bool) or not 30 <= ttl <= MAX_TTL:
            raise ActionError("invalid_policy", f"{where}: approval_ttl_seconds must be 30 to {MAX_TTL}")
        for cond in rule.get("when", []):
            try:
                C._check_condition(cond, where)
            except C.ContractError as exc:
                raise ActionError("invalid_policy", exc.message) from None
            if isinstance(cond.get("value"), dict):
                raise ActionError("invalid_policy", f"{where}: conditions compare to literals only")
    if len(json.dumps(spec)) > 64_000:
        raise ActionError("invalid_policy", "policy is too large")
    return spec


def register_policy(conn, workspace_id, name, spec):
    if not NAME.match(name or ""):
        raise ActionError("invalid_name", "Invalid policy name")
    validate_policy(spec)
    digest = sha256_json(spec)
    with tx(conn):
        same = conn.execute("SELECT * FROM action_policies WHERE workspace_id=? AND digest=?", (workspace_id, digest)).fetchone()
        if same is not None:
            return same, False
        version = conn.execute("SELECT COALESCE(MAX(version),0) FROM action_policies WHERE workspace_id=? AND name=?",
                               (workspace_id, name)).fetchone()[0] + 1
        pid = new_id("pol")
        conn.execute("INSERT INTO action_policies(id,workspace_id,name,version,spec_json,digest,created_at) VALUES (?,?,?,?,?,?,?)",
                     (pid, workspace_id, name, version, json.dumps(spec, sort_keys=True), digest, now_iso()))
    return conn.execute("SELECT * FROM action_policies WHERE id=?", (pid,)).fetchone(), True


def policy_view(row, with_spec=True):
    out = {"id": row["id"], "name": row["name"], "version": row["version"], "digest": row["digest"],
           "created_at": row["created_at"], "immutable": True}
    if with_spec:
        out["spec"] = json.loads(row["spec_json"])
    return out


def evaluate(spec, tool, environment, args):
    """Pure decision. Returns (decision, rule_id, reason, destructive, ttl)."""
    if environment not in spec.get("environments", list(ENVIRONMENTS)):
        return "deny", None, "environment_not_governed_by_policy", False, None
    for rule in spec["rules"]:
        if rule["tool"] != tool or environment not in rule.get("environments", spec.get("environments", list(ENVIRONMENTS))):
            continue
        if all(C.compare(c["op"], C.lookup(args, c["path"]), c.get("value")) is True for c in rule.get("when", [])):
            return (rule["decision"], rule["id"], f"matched_rule:{rule['id']}", bool(rule.get("destructive")),
                    rule.get("approval_ttl_seconds", DEFAULT_TTL))
    return "deny", None, "no_matching_rule", False, None


# ------------------------------------------------------------------ requests
def _expire(conn, workspace_id):
    stamp = now_iso()
    conn.execute("UPDATE action_requests SET status='expired' WHERE workspace_id=? AND status IN ('pending','approved','allowed') "
                 "AND expires_at IS NOT NULL AND expires_at <= ?", (workspace_id, stamp))


def create_request(conn, principal, policy_row, tool, environment, args, execution_ref, idempotency_key, provider=None):
    if not TOOL.match(tool or ""):
        raise ActionError("invalid_tool", "Invalid tool name")
    if environment not in ENVIRONMENTS:
        raise ActionError("invalid_environment", f"environment must be one of {', '.join(ENVIRONMENTS)}")
    if not isinstance(args, dict) or len(canonical_json(args)) > MAX_ARGS_BYTES:
        raise ActionError("invalid_args", f"args must be an object of at most {MAX_ARGS_BYTES} bytes")
    request_hash = sha256_json({"policy": policy_row["id"], "tool": tool, "environment": environment, "args": args,
                                "execution_ref": execution_ref, "provider": provider})
    with tx(conn):
        existing = conn.execute("SELECT * FROM action_requests WHERE workspace_id=? AND idempotency_key=?",
                                (principal.workspace_id, idempotency_key)).fetchone()
        if existing is not None:
            if existing["request_hash"] != request_hash or existing["requested_by"] != principal.key_id:
                raise ActionError("idempotency_conflict", "This Idempotency-Key was used for a different request", 409)
            return existing, False
        spec = json.loads(policy_row["spec_json"])
        decision, rule_id, reason, destructive, ttl = evaluate(spec, tool, environment, args)
        status = {"allow": "allowed", "deny": "denied", "require_approval": "pending"}[decision]
        expires = _iso_in(ttl) if decision == "require_approval" else _iso_in(ALLOWED_WINDOW) if decision == "allow" else None
        clean, _ = redact(args)
        rid = new_id("act")
        conn.execute(
            "INSERT INTO action_requests(id,workspace_id,policy_id,policy_digest,idempotency_key,request_hash,tool,environment,"
            "args_digest,args_json,execution_ref,rule_id,destructive,status,reason,requested_by,expires_at,created_at,provider) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, principal.workspace_id, policy_row["id"], policy_row["digest"], idempotency_key, request_hash, tool, environment,
             sha256_json(args), json.dumps(clean, sort_keys=True), execution_ref, rule_id, int(destructive), status, reason,
             principal.key_id, expires, now_iso(), provider))
    return conn.execute("SELECT * FROM action_requests WHERE id=?", (rid,)).fetchone(), True


def view(row):
    return {"id": row["id"], "status": row["status"], "tool": row["tool"], "environment": row["environment"],
            "args": json.loads(row["args_json"]), "args_digest": row["args_digest"], "execution_ref": row["execution_ref"],
            "provider": row["provider"],
            "policy_id": row["policy_id"], "rule_id": row["rule_id"], "destructive": bool(row["destructive"]),
            "reason": row["reason"], "decided_at": row["decided_at"], "decision_note": row["decision_note"],
            "expires_at": row["expires_at"], "consumed_at": row["consumed_at"], "created_at": row["created_at"]}


def get(conn, workspace_id, request_id):
    with tx(conn):
        _expire(conn, workspace_id)
    row = conn.execute("SELECT * FROM action_requests WHERE id=? AND workspace_id=?", (request_id, workspace_id)).fetchone()
    if row is None:
        raise ActionError("not_found", "Action request not found", 404)
    return row


def decide(conn, principal, request_id, decision, note):
    if "approve" not in principal.permissions:
        raise ActionError("forbidden", "This key lacks the approve permission", 403)
    row = get(conn, principal.workspace_id, request_id)
    if row["requested_by"] == principal.key_id:
        raise ActionError("separation_of_duties", "The key that requested an action cannot approve it", 403)
    if row["status"] != "pending":
        raise ActionError("not_pending", f"The request is {row['status']}, not pending", 409)
    new = "approved" if decision == "approve" else "rejected"
    with tx(conn):
        changed = conn.execute("UPDATE action_requests SET status=?, decided_by=?, decided_at=?, decision_note=? "
                               "WHERE id=? AND status='pending'", (new, principal.key_id, now_iso(), note, request_id)).rowcount
        if not changed:
            raise ActionError("not_pending", "The request was decided concurrently", 409)
    return conn.execute("SELECT * FROM action_requests WHERE id=?", (request_id,)).fetchone()


def consume(conn, principal, request_id, args):
    """Redeem a decision exactly once, for exactly the arguments that were decided on."""
    row = get(conn, principal.workspace_id, request_id)
    if row["requested_by"] != principal.key_id:
        raise ActionError("not_requester", "Only the key that made the request can redeem it", 403)
    if row["status"] == "consumed":
        raise ActionError("already_consumed", "This authorization was already used", 409)
    if row["status"] not in ("allowed", "approved"):
        raise ActionError("not_authorized", f"The request is {row['status']}", 409)
    if sha256_json(args) != row["args_digest"]:
        raise ActionError("args_mismatch", "The arguments differ from the ones that were authorized", 409)
    with tx(conn):
        changed = conn.execute("UPDATE action_requests SET status='consumed', consumed_at=? WHERE id=? AND status IN ('allowed','approved')",
                               (now_iso(), request_id)).rowcount
        if not changed:
            raise ActionError("already_consumed", "This authorization was already used", 409)
    return conn.execute("SELECT * FROM action_requests WHERE id=?", (request_id,)).fetchone()


def for_execution(conn, workspace_id, refs):
    """Control-plane records for an execution, used by contracts to check authorization independently of the agent."""
    if not refs:
        return []
    marks = ",".join("?" for _ in refs)
    return [{"tool": r["tool"], "args_digest": r["args_digest"], "status": r["status"], "environment": r["environment"],
             "rule_id": r["rule_id"], "decided_by": r["decided_by"]}
            for r in conn.execute(f"SELECT * FROM action_requests WHERE workspace_id=? AND execution_ref IN ({marks})",
                                  (workspace_id, *refs))]
