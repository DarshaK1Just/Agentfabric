"""Connector manifest v1 and its validator.

The validator returns every problem it finds (path + code + message) instead of raising on the first, so a catalog
import can report exactly why an entry is not schema-valid. Validation is structural and semantic only: it proves the
manifest is well formed and internally consistent, never that the integration works.
"""
import hashlib
import json
import re

SCHEMA_ID = "agentfabric.connector/v1"
MECHANISMS = ("otlp", "openinference", "openapi", "mcp", "http", "webhook", "event_stream", "sdk", "batch_import", "custom_adapter")
CATEGORIES = ("inference", "agent_framework", "tool_server", "automation", "retrieval", "ml_batch", "http_service",
              "business_application", "infrastructure", "observability", "data_store", "other")
AUTH_SCHEMES = ("none", "api_key", "bearer", "basic", "oauth2_client_credentials", "hmac_webhook", "mtls")
PAGINATION = ("none", "cursor", "offset", "page", "link")
CAPABILITY_LEVELS = ("L1", "L2", "L3", "L4", "L5")
LEVEL_NAMES = {"L1": "Observe", "L2": "Correlate", "L3": "Verify", "L4": "Reproduce", "L5": "Govern"}
ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,79}$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
READ_METHODS = ("GET", "HEAD")
TOP_LEVEL = {"schema", "id", "name", "version", "category", "mechanism", "description", "source", "endpoint", "auth", "health",
             "limits", "pagination", "retry", "capabilities", "observe", "webhook", "verification", "reproduction", "governance",
             "identity_mapping"}


class ManifestError(ValueError):
    pass


def manifest_digest(manifest):
    return hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _is_path(value):
    return isinstance(value, str) and value.startswith("/") and "://" not in value and ".." not in value.split("/")


def validate(manifest):
    """Return a list of ``{"path", "code", "message"}``; empty means schema-valid."""
    problems = []

    def bad(path, code, message):
        problems.append({"path": path, "code": code, "message": message})

    if not isinstance(manifest, dict):
        return [{"path": "", "code": "not_an_object", "message": "A manifest is a JSON object"}]
    for key in sorted(set(manifest) - TOP_LEVEL):
        bad(key, "unknown_field", "Unknown top-level field")
    if manifest.get("schema") != SCHEMA_ID:
        bad("schema", "wrong_schema", f"schema must be {SCHEMA_ID}")
    if not isinstance(manifest.get("id"), str) or not ID_RE.match(manifest["id"]):
        bad("id", "invalid_id", "id must match [a-z0-9][a-z0-9._-]{1,79}")
    if not isinstance(manifest.get("name"), str) or not 1 <= len(manifest["name"]) <= 120:
        bad("name", "invalid_name", "name is required (1-120 characters)")
    if not isinstance(manifest.get("version"), str) or not SEMVER_RE.match(manifest["version"]):
        bad("version", "invalid_version", "version must be semantic (1.2.3)")
    if manifest.get("category") not in CATEGORIES:
        bad("category", "invalid_category", f"category must be one of {', '.join(CATEGORIES)}")
    if manifest.get("mechanism") not in MECHANISMS:
        bad("mechanism", "invalid_mechanism", f"mechanism must be one of {', '.join(MECHANISMS)}")
    source = manifest.get("source")
    if not isinstance(source, dict) or source.get("origin") not in ("builtin", "catalog", "openapi", "mcp", "custom"):
        bad("source.origin", "invalid_source", "source.origin must be builtin, catalog, openapi, mcp or custom")
    elif not isinstance(source.get("license"), str) or not source["license"]:
        bad("source.license", "license_required", "A license (or 'proprietary') must be stated for provenance")

    auth = manifest.get("auth")
    if not isinstance(auth, dict) or auth.get("scheme") not in AUTH_SCHEMES:
        bad("auth.scheme", "invalid_auth", f"auth.scheme must be one of {', '.join(AUTH_SCHEMES)}")
    else:
        if auth["scheme"] != "none" and not isinstance(auth.get("scopes", []), list):
            bad("auth.scopes", "invalid_scopes", "scopes must be a list")
        rotation = auth.get("rotation_days")
        if rotation is not None and (not isinstance(rotation, int) or isinstance(rotation, bool) or not 1 <= rotation <= 3650):
            bad("auth.rotation_days", "invalid_rotation", "rotation_days must be 1-3650")
    health = manifest.get("health")
    if health is not None:
        if not isinstance(health, dict) or health.get("method", "GET") not in READ_METHODS or not _is_path(health.get("path")):
            bad("health", "invalid_health", "health needs a GET/HEAD method and a relative path")
        elif not all(isinstance(c, int) and 100 <= c <= 599 for c in health.get("expect_status", [200])):
            bad("health.expect_status", "invalid_status", "expect_status must be HTTP status codes")
        elif not isinstance(health.get("requires_auth", False), bool):
            bad("health.requires_auth", "invalid_health", "requires_auth must be true or false")
    limits = manifest.get("limits")
    if limits is not None and (not isinstance(limits, dict) or not isinstance(limits.get("rate_per_s"), (int, float))
                               or not 0 < limits["rate_per_s"] <= 1000 or not 1 <= limits.get("burst", 1) <= 1000):
        bad("limits", "invalid_limits", "limits.rate_per_s must be in (0, 1000] and burst in [1, 1000]")
    pagination = manifest.get("pagination")
    if pagination is not None and (not isinstance(pagination, dict) or pagination.get("style") not in PAGINATION):
        bad("pagination.style", "invalid_pagination", f"pagination.style must be one of {', '.join(PAGINATION)}")
    elif isinstance(pagination, dict) and not (isinstance(pagination.get("page_size", 100), int) and 1 <= pagination.get("page_size", 100) <= 1000):
        bad("pagination.page_size", "invalid_pagination", "page_size must be 1-1000")
    retry = manifest.get("retry")
    if retry is not None:
        if (not isinstance(retry, dict) or not isinstance(retry.get("max_attempts", 1), int) or not 1 <= retry.get("max_attempts", 1) <= 10
                or retry.get("backoff_s", 0) < 0):
            bad("retry", "invalid_retry", "retry.max_attempts must be 1-10 and backoff_s non-negative")
    observe = manifest.get("observe")
    if observe is not None and (not isinstance(observe, dict) or not _is_path(observe.get("path"))
                                or observe.get("method", "GET") not in READ_METHODS):
        bad("observe", "invalid_observe", "observe needs a relative GET/HEAD path")
    elif isinstance(observe, dict) and "record" in observe and not (
            isinstance(observe["record"], dict) and isinstance(observe["record"].get("key"), str) and observe["record"]["key"].startswith("$.")):
        bad("observe.record", "invalid_record_mapping", "observe.record.key must be a $.path to a field that identifies a record")
    webhook = manifest.get("webhook")
    if webhook is not None:
        mapping = webhook.get("mapping") if isinstance(webhook, dict) else None
        if not isinstance(mapping, dict) or not {"event_id", "execution_id", "kind"} <= set(mapping):
            bad("webhook.mapping", "invalid_webhook", "webhook.mapping must map event_id, execution_id and kind")
        if isinstance(auth, dict) and auth.get("scheme") != "hmac_webhook":
            bad("webhook", "webhook_needs_signature", "A webhook connector must use auth.scheme hmac_webhook")

    capabilities = manifest.get("capabilities")
    declared = []
    if not isinstance(capabilities, dict) or not capabilities:
        bad("capabilities", "capabilities_required", "Declare at least capability L1")
    else:
        for level, entry in capabilities.items():
            if level not in CAPABILITY_LEVELS:
                bad(f"capabilities.{level}", "unknown_level", f"levels are {', '.join(CAPABILITY_LEVELS)}")
            elif not isinstance(entry, dict) or not isinstance(entry.get("supported"), bool):
                bad(f"capabilities.{level}", "invalid_capability", "each level needs {'supported': true|false}")
            elif entry["supported"]:
                declared.append(level)
        order = {lvl: i for i, lvl in enumerate(CAPABILITY_LEVELS)}
        for level in declared:
            below = CAPABILITY_LEVELS[order[level] - 1] if order[level] else None
            if below and below not in declared:
                bad(f"capabilities.{level}", "level_gap", f"{level} requires {below}: a higher level cannot be claimed without the one below")
        if declared and "L1" not in declared:
            bad("capabilities.L1", "l1_required", "L1 Observe is the base of every connector")

    verification = manifest.get("verification")
    if "L3" in declared:
        if not isinstance(verification, dict) or verification.get("read_only") is not True:
            bad("verification.read_only", "verification_must_be_read_only", "L3 needs a verification contract with read_only: true")
        else:
            objects = verification.get("objects")
            if not isinstance(objects, dict) or not objects:
                bad("verification.objects", "verification_objects_required", "Name the objects that can be read back")
            else:
                for name, spec in objects.items():
                    if (not isinstance(spec, dict) or spec.get("method", "GET") not in READ_METHODS or not _is_path(spec.get("path"))
                            or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name)):
                        bad(f"verification.objects.{name}", "invalid_verification_object",
                            "each object needs a lower_snake name, a GET/HEAD method and a relative path")
            authority = verification.get("authority")
            if not isinstance(authority, dict) or not _is_path(authority.get("account_path")) or not authority.get("account_field"):
                bad("verification.authority", "authority_required",
                    "Read-back must be bound to a provider-verified account (account_path and account_field)")
    elif verification is not None:
        bad("verification", "verification_without_l3", "A verification block is only valid when L3 is declared")
    if "L4" in declared and not (isinstance(manifest.get("reproduction"), dict) and manifest["reproduction"].get("harness")):
        bad("reproduction.harness", "reproduction_required", "L4 needs a reproduction harness reference")
    if "L5" in declared and not (isinstance(manifest.get("governance"), dict) and manifest["governance"].get("policy")):
        bad("governance.policy", "governance_required", "L5 needs a governance policy reference")
    return problems


def highest_declared(manifest):
    caps = manifest.get("capabilities") or {}
    levels = [lvl for lvl in CAPABILITY_LEVELS if (caps.get(lvl) or {}).get("supported") is True]
    return levels[-1] if levels else None
