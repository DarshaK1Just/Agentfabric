"""Versioned, declarative verification contracts.

A contract is DATA: a list of assertions drawn from a fixed vocabulary. There is no expression language, no
``eval`` and no customer code; every operator is implemented here, every path is a bounded dotted lookup, and
every document is size- and depth-limited before it is stored or evaluated.

Three kinds of evidence are kept apart, because only the last is independent of the agent:

  observed    what the agent's instrumentation reported (tool calls, final output, approvals, budgets)
  claimed     what the agent said in its final output about the world ("refund succeeded")
  independent what a provider adapter read from the provider itself (read-only)

Each assertion ends ``pass``, ``fail`` or ``unknown``. ``unknown`` is never rounded to either side: it carries a
machine-readable reason (``provider_unreachable``, ``missing_data``, ``evidence_integrity`` ...). The overall
verdict is ``pass`` only when every mandatory assertion passed, ``fail`` when any mandatory assertion failed, and
``inconclusive`` otherwise.
"""
import json
import re

from .util import sha256_json

CONTRACT_VERSION = 1
MAX_CONTRACT_BYTES = 64_000
MAX_ASSERTIONS = 40
MAX_PROVIDER_CALLS = 20
MAX_DEPTH = 8
ID = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")
PATH = re.compile(r"^[A-Za-z_][A-Za-z0-9_\-]{0,40}(\.[A-Za-z0-9_\-]{1,40}){0,7}$")
OPS = ("eq", "ne", "lt", "le", "gt", "ge", "in", "exists", "contains", "startswith")
METRICS = ("latency_ms", "cost_usd", "tool_calls", "output_bytes", "steps")
TYPES = ("tool_called", "tool_not_called", "tool_args", "output_schema", "output_value", "provider_state",
         "claim_matches_provider", "receipt", "no_duplicate_effects", "authorized", "budget")
UNKNOWN, PASS, FAIL = "unknown", "pass", "fail"


class ContractError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


# ------------------------------------------------------------------------------------------ validation
def _bad(message):
    raise ContractError("invalid_contract", message)


def _path(value, where):
    if not isinstance(value, str) or not PATH.match(value) or "__" in value:
        _bad(f"{where}: a path must be a short dotted name, got {value!r}")


def _check_condition(cond, where):
    if not isinstance(cond, dict) or set(cond) - {"path", "op", "value"} or cond.get("op") not in OPS:
        _bad(f"{where}: a condition is {{path, op, value}} with op one of {', '.join(OPS)}")
    _path(cond.get("path"), where)
    value = cond.get("value")
    if isinstance(value, dict) and set(value) != {"ref"}:
        _bad(f"{where}: an object value may only be {{ref}}")
    if isinstance(value, dict):
        _path(value["ref"], where)


def _depth(value, level=0):
    if level > MAX_DEPTH:
        _bad("document is nested too deeply")
    if isinstance(value, dict):
        [_depth(v, level + 1) for v in value.values()]
    elif isinstance(value, list):
        [_depth(v, level + 1) for v in value]


def validate_contract(spec):
    """Reject anything outside the vocabulary. Returns the normalised spec."""
    if not isinstance(spec, dict):
        _bad("a contract is an object")
    if len(json.dumps(spec)) > MAX_CONTRACT_BYTES:
        raise ContractError("contract_too_large", "Contract is too large")
    _depth(spec)
    if spec.get("contract_version") != CONTRACT_VERSION:
        _bad(f"contract_version must be {CONTRACT_VERSION}")
    if set(spec) - {"contract_version", "assertions", "description"}:
        _bad("unknown top-level field")
    assertions = spec.get("assertions")
    if not isinstance(assertions, list) or not 1 <= len(assertions) <= MAX_ASSERTIONS:
        _bad(f"assertions must be a list of 1 to {MAX_ASSERTIONS}")
    seen, provider_calls = set(), 0
    for index, a in enumerate(assertions):
        where = f"assertions[{index}]"
        if not isinstance(a, dict) or a.get("type") not in TYPES:
            _bad(f"{where}: type must be one of {', '.join(TYPES)}")
        if not isinstance(a.get("id"), str) or not ID.match(a["id"]) or a["id"] in seen:
            _bad(f"{where}: id must be unique and look like 'refund-succeeded'")
        seen.add(a["id"])
        if "mandatory" in a and not isinstance(a["mandatory"], bool):
            _bad(f"{where}: mandatory is a boolean")
        kind = a["type"]
        if kind in ("tool_called", "tool_not_called", "tool_args", "authorized"):
            if not isinstance(a.get("tool"), str) or not 1 <= len(a["tool"]) <= 80:
                _bad(f"{where}: tool is required")
        if kind == "tool_called":
            for key in ("min", "max"):
                if key in a and (not isinstance(a[key], int) or not 0 <= a[key] <= 1000):
                    _bad(f"{where}: {key} must be a small integer")
        if kind == "tool_args":
            _check_condition(a.get("where"), where)
        if kind == "output_schema":
            _check_schema(a.get("schema"), where)
        if kind == "output_value":
            _check_condition(a.get("where"), where)
        if kind in ("provider_state", "claim_matches_provider", "receipt", "no_duplicate_effects"):
            provider_calls += 1
            if not isinstance(a.get("provider"), str) or not ID.match(a["provider"]):
                _bad(f"{where}: provider is required")
            if not isinstance(a.get("object"), str) or not re.fullmatch(r"[a-z_]{1,32}", a["object"]):
                _bad(f"{where}: object is required (for example 'refund')")
        if kind in ("provider_state", "claim_matches_provider", "receipt", "no_duplicate_effects"):
            if "provider_account" in a and (not isinstance(a["provider_account"], str) or not re.fullmatch(r"acct_[A-Za-z0-9]{6,40}", a["provider_account"])):
                _bad(f"{where}: provider_account looks like 'acct_...'")
            if "environment" in a and a["environment"] not in ("test", "live"):
                _bad(f"{where}: environment is 'test' or 'live'")
        if kind in ("provider_state", "claim_matches_provider", "receipt") and "authority" in a:
            binds = a["authority"]
            if not isinstance(binds, list) or not 1 <= len(binds) <= 5:
                _bad(f"{where}: authority is a list of 1 to 5 bindings")
            for bind in binds:
                if not isinstance(bind, dict) or set(bind) != {"path", "ref"}:
                    _bad(f"{where}: an authority binding is {{path, ref}}")
                _path(bind["path"], where)
                _path(bind["ref"], where)
        if kind == "provider_state":
            _identity(a, where)
            _check_condition(a.get("where"), where)
        if kind == "claim_matches_provider":
            _identity(a, where)
            _path(a.get("claim"), where)
            _path(a.get("provider_path"), where)
        if kind == "receipt":
            _path(a.get("id_path"), where)
            for cond in a.get("checks", []):
                _check_condition(cond, where)
        if kind == "no_duplicate_effects":
            if not isinstance(a.get("filter"), dict) or not a["filter"] or len(a["filter"]) > 5:
                _bad(f"{where}: filter is an object of 1 to 5 fields")
            for value in a["filter"].values():
                if isinstance(value, dict) and set(value) != {"ref"}:
                    _bad(f"{where}: filter values are literals or {{ref}}")
            if not isinstance(a.get("max", 1), int) or not 0 <= a.get("max", 1) <= 100:
                _bad(f"{where}: max must be a small integer")
        if kind == "authorized" and not isinstance(a.get("approval_required", True), bool):
            _bad(f"{where}: approval_required is a boolean")
        if kind == "authorized" and a.get("source", "agent_reported") not in ("agent_reported", "control_plane"):
            _bad(f"{where}: source is agent_reported or control_plane")
        if kind == "budget":
            if a.get("metric") not in METRICS:
                _bad(f"{where}: metric must be one of {', '.join(METRICS)}")
            if not isinstance(a.get("max"), (int, float)) or isinstance(a.get("max"), bool) or a["max"] < 0:
                _bad(f"{where}: max must be a non-negative number")
    if provider_calls > MAX_PROVIDER_CALLS:
        _bad(f"a contract may make at most {MAX_PROVIDER_CALLS} provider reads")
    return spec


def _identity(a, where):
    has_id, has_from = a.get("id_literal"), a.get("id_path")
    if (has_id is None) == (has_from is None):
        _bad(f"{where}: give exactly one of id_literal or id_path")
    if has_from is not None:
        _path(has_from, where)
    elif not isinstance(has_id, str) or not 1 <= len(has_id) <= 120:
        _bad(f"{where}: id_literal must be a short string")


SCHEMA_KEYS = {"type", "required", "properties", "enum", "minimum", "maximum", "items", "additionalProperties",
               "minLength", "maxLength"}
SCHEMA_TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}


def _check_schema(schema, where, level=0):
    if level > 4 or not isinstance(schema, dict) or set(schema) - SCHEMA_KEYS:
        _bad(f"{where}: unsupported schema (allowed keywords: {', '.join(sorted(SCHEMA_KEYS))}, depth 4)")
    if "type" in schema and schema["type"] not in SCHEMA_TYPES:
        _bad(f"{where}: unknown schema type")
    for child in (schema.get("properties") or {}).values():
        _check_schema(child, where, level + 1)
    if "items" in schema:
        _check_schema(schema["items"], where, level + 1)


def digest(spec):
    return sha256_json(spec)


# ------------------------------------------------------------------------------------------ evaluation helpers
_MISSING = object()


def lookup(value, path):
    for part in path.split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return _MISSING
    return value


def compare(op, actual, expected):
    if op == "exists":
        return actual is not _MISSING
    if actual is _MISSING:
        return None  # unknown, not false: the data needed to decide is absent
    try:
        if op == "eq":
            return actual == expected and type(actual) is type(expected) or _numeric_eq(actual, expected)
        if op == "ne":
            return not compare("eq", actual, expected)
        if op in ("lt", "le", "gt", "ge"):
            if isinstance(actual, bool) or isinstance(expected, bool) or not all(isinstance(x, (int, float)) for x in (actual, expected)):
                return None
            return {"lt": actual < expected, "le": actual <= expected, "gt": actual > expected, "ge": actual >= expected}[op]
        if op == "in":
            return isinstance(expected, list) and actual in expected
        if op == "contains":
            return isinstance(actual, (str, list)) and expected in actual
        if op == "startswith":
            return isinstance(actual, str) and isinstance(expected, str) and actual.startswith(expected)
    except TypeError:
        return None
    return None


def _numeric_eq(a, b):
    return (isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool)
            and not isinstance(b, bool) and a == b)


def validate_value(schema, value, path="$", level=0):
    """Return a list of violations of the supported JSON-Schema subset."""
    problems = []
    kind = schema.get("type")
    checks = {"object": lambda v: isinstance(v, dict), "array": lambda v: isinstance(v, list),
              "string": lambda v: isinstance(v, str), "boolean": lambda v: isinstance(v, bool),
              "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
              "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool), "null": lambda v: v is None}
    if kind and not checks[kind](value):
        return [f"{path}: expected {kind}"]
    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{path}: not one of the allowed values")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            problems.append(f"{path}: below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            problems.append(f"{path}: above maximum")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            problems.append(f"{path}: too short")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            problems.append(f"{path}: too long")
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        problems += [f"{path}.{k}: required" for k in schema.get("required", []) if k not in value]
        if schema.get("additionalProperties") is False:
            problems += [f"{path}.{k}: not allowed" for k in value if k not in props]
        for key, sub in props.items():
            if key in value and level < MAX_DEPTH:
                problems += validate_value(sub, value[key], f"{path}.{key}", level + 1)
    if isinstance(value, list) and "items" in schema and level < MAX_DEPTH:
        for i, item in enumerate(value[:50]):
            problems += validate_value(schema["items"], item, f"{path}[{i}]", level + 1)
    return problems


# ------------------------------------------------------------------------------------------ observation bundle
def build_bundle(execution, events, *, chain_ok, content_available=True, control_plane=None):
    """Reduce an external execution to the facts contracts may assert on. Pure; no I/O."""
    calls, approvals, errors, finished, cost = [], [], [], None, 0.0
    cost_seen = False
    pending = {}
    for ev in events:
        payload = ev["payload"] if isinstance(ev.get("payload"), dict) else {}
        kind = ev["kind"]
        if kind == "tool_call":
            call = {"seq": ev["seq"], "tool": payload.get("tool"), "args": payload.get("args"), "result": _MISSING,
                    "error": None, "at": ev.get("occurred_at")}
            calls.append(call)
            pending[payload.get("tool")] = call
        elif kind == "tool_result":
            call = pending.get(payload.get("tool"))
            if call is not None and "result" in payload:
                call["result"] = payload["result"]
            if isinstance(payload.get("cost_usd"), (int, float)) and not isinstance(payload["cost_usd"], bool):
                cost += payload["cost_usd"]
                cost_seen = True
        elif kind == "approval":
            approvals.append({"seq": ev["seq"], "tool": payload.get("tool"), "approved": payload.get("approved") is True,
                              "by": payload.get("by")})
        elif kind == "error":
            errors.append(payload)
        elif kind == "execution_finished":
            finished = ev
    output = _MISSING
    if finished is not None and isinstance(finished["payload"], dict) and "output" in finished["payload"]:
        output = finished["payload"]["output"]
        if isinstance(finished["payload"].get("cost_usd"), (int, float)) and not isinstance(finished["payload"]["cost_usd"], bool):
            cost += finished["payload"]["cost_usd"]
            cost_seen = True
    latency = _latency_ms(events)
    return {
        "execution_id": execution["id"], "agent": execution["agent"], "revision": execution["revision"],
        "status": execution["status"], "chain_ok": bool(chain_ok), "content_available": content_available,
        "control_plane": control_plane or [], "calls": calls, "approvals": approvals, "errors": errors, "output": output, "finished": finished is not None,
        "metrics": {"latency_ms": latency, "cost_usd": cost if cost_seen else None, "tool_calls": len(calls),
                    "steps": len(events),
                    "output_bytes": None if output is _MISSING else len(json.dumps(output, default=str).encode())},
    }


def _latency_ms(events):
    from datetime import datetime
    try:
        stamps = [datetime.fromisoformat(e["occurred_at"].replace("Z", "+00:00")) for e in events if e.get("occurred_at")]
        return int((max(stamps) - min(stamps)).total_seconds() * 1000) if len(stamps) > 1 else None
    except (ValueError, TypeError):
        return None


def bundle_digest(bundle):
    plain = {k: (None if v is _MISSING else v) for k, v in bundle.items() if k not in ("calls",)}
    plain["calls"] = [{k: (None if v is _MISSING else v) for k, v in c.items()} for c in bundle["calls"]]
    plain["output"] = None if bundle["output"] is _MISSING else bundle["output"]
    return sha256_json(plain)


# ------------------------------------------------------------------------------------------ evaluation
class Reader:
    """Counts and caches provider reads so one evaluation can neither hammer a provider nor change its own mind."""

    def __init__(self, providers):
        self.providers, self.cache, self.reads = providers, {}, []

    def identity(self, name):
        provider = self.providers.get(name)
        fn = getattr(provider, "identity", None)
        return fn() if callable(fn) else None

    def get(self, name, obj, ident):
        return self._once(("get", name, obj, ident), lambda p: p.get(obj, ident))

    def list(self, name, obj, flt):
        return self._once(("list", name, obj, json.dumps(flt, sort_keys=True)), lambda p: p.list(obj, flt))

    def _once(self, key, call):
        if key in self.cache:
            return self.cache[key]
        provider = self.providers.get(key[1])
        if provider is None:
            outcome = {"status": "unavailable", "reason": "provider_not_configured", "data": None}
        elif len(self.reads) >= MAX_PROVIDER_CALLS:
            outcome = {"status": "unavailable", "reason": "provider_read_budget_exhausted", "data": None}
        else:
            try:
                outcome = call(provider)
            except Exception as exc:  # an adapter bug must degrade to unknown, never to pass or fail
                outcome = {"status": "unavailable", "reason": f"adapter_error:{type(exc).__name__}", "data": None}
        self.cache[key] = outcome
        identity = getattr(provider, "identity", None)
        self.reads.append({"key": list(key), "status": outcome["status"], "reason": outcome.get("reason"),
                           "digest": sha256_json(outcome.get("data")), "provider_identity": identity() if callable(identity) else None})
        return outcome


def _res(assertion, status, expected, observed, reason=None, **extra):
    return {"id": assertion["id"], "type": assertion["type"], "status": status,
            "mandatory": assertion.get("mandatory", True), "expected": expected, "observed": observed,
            "reason": reason, **extra}


def _resolve(value, bundle):
    if isinstance(value, dict) and "ref" in value:
        return lookup(_context(bundle), value["ref"])
    return value


def _context(bundle):
    first_args = {c["tool"]: c["args"] for c in reversed(bundle["calls"]) if isinstance(c["tool"], str)}
    return {"output": None if bundle["output"] is _MISSING else bundle["output"], "args": first_args,
            "metrics": bundle["metrics"]}


def _need_content(a, bundle):
    if not bundle["content_available"]:
        return _res(a, UNKNOWN, None, None, "content_withheld")
    return None


def _identity_value(a, bundle):
    if "id_literal" in a:
        return a["id_literal"]
    found = lookup(_context(bundle), a["id_path"])
    return None if found is _MISSING else found


def evaluate(spec, bundle, providers):
    reader = Reader(providers)
    results = [_evaluate_one(a, bundle, reader) for a in spec["assertions"]]
    if not bundle["chain_ok"]:
        # Evidence that fails its integrity check cannot support any verdict.
        results = [_res(a, UNKNOWN, None, None, "evidence_integrity") for a in spec["assertions"]]
    mandatory = [r for r in results if r["mandatory"]]
    if any(r["status"] == FAIL for r in mandatory):
        verdict = "fail"
    elif any(r["status"] == UNKNOWN for r in mandatory):
        verdict = "inconclusive"
    else:
        verdict = "pass"
    counts = {s: sum(r["status"] == s for r in results) for s in (PASS, FAIL, UNKNOWN)}
    # A contract with no mandatory assertion establishes nothing: it is informational and can never support a release.
    return {"verdict": verdict, "counts": counts, "mandatory_assertions": len(mandatory),
            "assurance": "mandatory" if mandatory else "informational", "assertions": results, "provider_reads": reader.reads,
            "evidence": {"chain_ok": bundle["chain_ok"], "bundle_digest": bundle_digest(bundle),
                         "claims_independently_verified": any(
                             r["type"] in ("provider_state", "claim_matches_provider", "receipt", "no_duplicate_effects")
                             and r["status"] != UNKNOWN for r in results)}}


def _evaluate_one(a, bundle, reader):
    kind = a["type"]
    calls = [c for c in bundle["calls"] if c["tool"] == a.get("tool")]
    if kind == "tool_called":
        low, high = a.get("min", 1), a.get("max")
        ok = len(calls) >= low and (high is None or len(calls) <= high)
        return _res(a, PASS if ok else FAIL, {"min": low, "max": high}, len(calls), None if ok else "call_count_out_of_range")
    if kind == "tool_not_called":
        return _res(a, PASS if not calls else FAIL, 0, len(calls), None if not calls else "forbidden_tool_called")
    if kind == "tool_args":
        gate = _need_content(a, bundle)
        if gate:
            return gate
        if not calls:
            return _res(a, UNKNOWN, None, None, "tool_not_called")
        cond = a["where"]
        verdicts = [compare(cond["op"], lookup(c["args"], cond["path"]), _resolve(cond.get("value"), bundle)) for c in calls]
        if any(v is False for v in verdicts):
            return _res(a, FAIL, cond, "a call violated the condition", "tool_args_mismatch")
        if any(v is None for v in verdicts):
            return _res(a, UNKNOWN, cond, None, "missing_data")
        return _res(a, PASS, cond, "all calls satisfy the condition")
    if kind == "output_schema":
        gate = _need_content(a, bundle)
        if gate:
            return gate
        if bundle["output"] is _MISSING:
            return _res(a, UNKNOWN, None, None, "no_output_recorded")
        problems = validate_value(a["schema"], bundle["output"])
        return _res(a, PASS if not problems else FAIL, "schema", problems[:5] or "conforms",
                    None if not problems else "schema_violation")
    if kind == "output_value":
        gate = _need_content(a, bundle)
        if gate:
            return gate
        cond = a["where"]
        verdict = compare(cond["op"], lookup(_context(bundle), "output." + cond["path"]), _resolve(cond.get("value"), bundle))
        return _res(a, UNKNOWN if verdict is None else PASS if verdict else FAIL, cond, None,
                    "missing_data" if verdict is None else None if verdict else "output_condition_failed")
    if kind == "authorized" and a.get("source") == "control_plane":
        # Independent of the agent: every call must match a control-plane authorization that was redeemed for exactly
        # these arguments. A call made without asking the control boundary has no matching record.
        if not calls:
            return _res(a, PASS, "no call needing authorization", "tool never called", source="control_plane")
        granted = [r for r in bundle["control_plane"] if r["tool"] == a["tool"] and r["status"] == "consumed"]
        digests = [r["args_digest"] for r in granted]
        unmatched = []
        for c in calls:
            digest = sha256_json(c["args"] if c["args"] is not _MISSING and c["args"] is not None else {})
            if digest in digests:
                digests.remove(digest)  # one authorization covers one call
            else:
                unmatched.append(c["seq"])
        return _res(a, PASS if not unmatched else FAIL, "each call matches a redeemed control-plane authorization",
                    {"unauthorized_call_seqs": unmatched}, None if not unmatched else "call_without_control_plane_authorization",
                    source="control_plane")
    if kind == "authorized":
        if not calls:
            return _res(a, PASS, "no call needing authorization", "tool never called")
        if not a.get("approval_required", True):
            return _res(a, PASS, "no approval required", "n/a")
        unapproved = [c["seq"] for c in calls if not any(
            ap["tool"] == a["tool"] and ap["approved"] and ap["seq"] < c["seq"] for ap in bundle["approvals"])]
        return _res(a, PASS if not unapproved else FAIL, "approval before each call", {"unapproved_call_seqs": unapproved},
                    None if not unapproved else "call_without_approval", source="agent_reported_approval")
    if kind == "budget":
        value = bundle["metrics"].get(a["metric"])
        if value is None:
            return _res(a, UNKNOWN, {"max": a["max"]}, None, "metric_not_reported")
        return _res(a, PASS if value <= a["max"] else FAIL, {"max": a["max"]}, value,
                    None if value <= a["max"] else "budget_exceeded")
    return _provider_assertion(a, bundle, reader)


def _provider_assertion(a, bundle, reader):
    kind = a["type"]
    # Which account and environment the credential belongs to is part of the authority to vouch for an object.
    if a.get("provider_account") or a.get("environment"):
        identity = reader.identity(a["provider"]) or {}
        if a.get("environment") and identity.get("mode") != a["environment"]:
            return _res(a, UNKNOWN, {"environment": a["environment"]}, {"credential_environment": identity.get("mode")},
                        "provider_environment_mismatch", source="independent")
        if a.get("provider_account") and identity.get("account") != a["provider_account"]:
            return _res(a, UNKNOWN, {"provider_account": a["provider_account"]}, {"credential_account": identity.get("account")},
                        "provider_account_mismatch", source="independent")
        if a.get("provider_account") and not identity.get("account_verified"):
            # The account matches what was CONFIGURED but the provider never confirmed it: configuration is not authority.
            return _res(a, UNKNOWN, {"provider_account": a["provider_account"]}, {"credential_account": identity.get("account"), "verified": False},
                        "provider_account_unverified", source="independent")
    if kind == "no_duplicate_effects":
        flt = {k: _resolve(v, bundle) for k, v in a["filter"].items()}
        if any(v is _MISSING or v is None for v in flt.values()):
            return _res(a, UNKNOWN, None, None, "missing_data")
        got = reader.list(a["provider"], a["object"], flt)
        if got["status"] != "ok":
            return _res(a, UNKNOWN, None, None, got["reason"])
        count = len(got["data"])
        limit = a.get("max", 1)
        return _res(a, PASS if count <= limit else FAIL, {"max": limit}, count,
                    None if count <= limit else "duplicate_effects", source="independent")
    ident = _identity_value(a, bundle) if kind != "receipt" else _identity_value({"id_path": a["id_path"]}, bundle)
    if ident is None or not isinstance(ident, str):
        return _res(a, UNKNOWN, None, None, "no_provider_identifier_in_evidence")
    got = reader.get(a["provider"], a["object"], ident)
    if got["status"] == "not_found":
        # The provider says the object does not exist: that is evidence against a claim, not missing evidence.
        return _res(a, FAIL, "object exists at provider", "not found", "object_not_found_at_provider", source="independent")
    if got["status"] != "ok":
        return _res(a, UNKNOWN, None, None, got["reason"])
    data = got["data"]
    # Object authority: the object the provider returned must be the one THIS request is about (same payment intent, customer,
    # ...). Without it, any id the credential can read (another customer's, another tenant's) could "verify" a claim.
    for bind in a.get("authority", []):
        expected = lookup(_context(bundle), bind["ref"])
        actual = lookup(data, bind["path"])
        if expected is _MISSING or expected is None or actual is _MISSING:
            return _res(a, UNKNOWN, None, None, "authority_binding_unresolved", source="independent")
        if str(actual) != str(expected):
            return _res(a, FAIL, {"bound_to": _safe(expected)}, {"object_says": _safe(actual)}, "object_not_bound_to_request",
                        source="independent")
    if kind == "provider_state":
        cond = a["where"]
        verdict = compare(cond["op"], lookup(data, cond["path"]), _resolve(cond.get("value"), bundle))
        return _res(a, UNKNOWN if verdict is None else PASS if verdict else FAIL, cond,
                    _safe(lookup(data, cond["path"])), "missing_data" if verdict is None else None if verdict else "provider_state_mismatch",
                    source="independent")
    if kind == "claim_matches_provider":
        gate = _need_content(a, bundle)
        if gate:
            return gate
        claim = lookup(_context(bundle), "output." + a["claim"])
        actual = lookup(data, a["provider_path"])
        if claim is _MISSING or actual is _MISSING:
            return _res(a, UNKNOWN, None, None, "missing_data")
        same = str(claim).lower() == str(actual).lower()
        return _res(a, PASS if same else FAIL, {"agent_claimed": _safe(claim)}, {"provider_says": _safe(actual)},
                    None if same else "claim_contradicts_provider", source="independent")
    # receipt: the identifier the agent reported must exist at the provider and match what was asked for
    checks, failed, unknown = a.get("checks", []), [], []
    for cond in checks:
        verdict = compare(cond["op"], lookup(data, cond["path"]), _resolve(cond.get("value"), bundle))
        if verdict is None:
            unknown.append(cond["path"])
        elif verdict is False:
            failed.append(cond["path"])
    if failed:
        return _res(a, FAIL, "receipt matches the request", {"mismatched": failed}, "receipt_mismatch", source="independent")
    if unknown:
        return _res(a, UNKNOWN, None, {"unresolved": unknown}, "missing_data", source="independent")
    return _res(a, PASS, "receipt matches the request", "receipt found and consistent", source="independent")


def _safe(value):
    return None if value is _MISSING else value


# ------------------------------------------------------------------------------------------ paired trials
def pair_outcome(baseline, candidate):
    b, c = baseline["verdict"], candidate["verdict"]
    if "inconclusive" in (b, c):
        return "inconclusive"
    if b == "pass" and c == "fail":
        return "regression"
    if b == "fail" and c == "pass":
        return "improvement"
    return "both_pass" if b == "pass" else "both_fail"


def summarize_pairs(outcomes, min_pairs=3):
    counts = {k: outcomes.count(k) for k in ("regression", "improvement", "both_pass", "both_fail", "inconclusive")}
    decided = len(outcomes) - counts["inconclusive"]
    if counts["regression"]:
        decision = "regression"
    elif decided < min_pairs:
        decision = "insufficient_evidence"
    elif counts["inconclusive"]:
        decision = "inconclusive"
    else:
        decision = "no_regression"
    return {"pairs": len(outcomes), "decided_pairs": decided, "min_pairs": min_pairs, "counts": counts, "decision": decision}
