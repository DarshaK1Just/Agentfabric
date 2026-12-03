"""Derive manifests from existing ecosystems instead of hand-writing adapters.

Each importer only produces what the source document actually proves: an OpenAPI document proves the operations it lists,
an MCP ``tools/list`` result proves tool names and input schemas. Neither can prove that the service is reachable, that a
credential works, or that an outcome can be verified, so imported manifests declare L1 only and carry their provenance.
"""
import re

from .manifest import SCHEMA_ID, validate

_SLUG = re.compile(r"[^a-z0-9]+")


def slug(text, fallback="connector"):
    value = _SLUG.sub("-", str(text or "").lower()).strip("-")[:60]
    return value if len(value) >= 2 else fallback


def _scheme_from_openapi(document):
    schemes = ((document.get("components") or {}).get("securitySchemes")) or {}
    for spec in schemes.values():
        if not isinstance(spec, dict):
            continue
        if spec.get("type") == "http" and spec.get("scheme", "").lower() == "bearer":
            return "bearer"
        if spec.get("type") == "http" and spec.get("scheme", "").lower() == "basic":
            return "basic"
        if spec.get("type") == "apiKey":
            return "api_key"
        if spec.get("type") == "oauth2":
            return "oauth2_client_credentials"
    return "none"


def from_openapi(document, *, category="http_service", license="unspecified", ref=None):
    """One manifest from an OpenAPI 3 document. Read operations become observable endpoints; write operations are
    recorded as *not covered* and never become a capability."""
    info = document.get("info") or {}
    reads, writes, health = [], 0, None
    for path, item in (document.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        for method, op in item.items():
            if method.lower() == "get" and isinstance(op, dict) and "{" not in path:
                reads.append(path)
                if health is None and re.search(r"health|ping|status|ready", path, re.I):
                    health = path
            elif method.lower() in ("post", "put", "patch", "delete"):
                writes += 1
    manifest = {"schema": SCHEMA_ID, "id": "openapi." + slug(info.get("title"), "service"), "name": str(info.get("title") or "OpenAPI service")[:120],
                "version": str(info.get("version") or "0.0.0") if re.match(r"^\d+\.\d+\.\d+", str(info.get("version") or "")) else "0.0.0",
                "category": category, "mechanism": "openapi", "description": str(info.get("description") or "")[:500],
                "source": {"origin": "openapi", "license": license, **({"ref": ref} if ref else {})},
                "auth": {"scheme": _scheme_from_openapi(document)},
                "capabilities": {"L1": {"supported": bool(reads), "notes": f"{len(reads)} read operation(s) documented; {writes} write operation(s) not covered"}}}
    servers = document.get("servers") or []
    if servers and isinstance(servers[0], dict) and isinstance(servers[0].get("url"), str):
        manifest["endpoint"] = {"base_url": servers[0]["url"]}
    if health:
        manifest["health"] = {"method": "GET", "path": health, "expect_status": [200]}
    if reads:
        manifest["observe"] = {"path": sorted(reads, key=lambda p: (p != health, len(p)))[0], "method": "GET"}
    return manifest


def from_mcp_tools(server_name, tools, *, version="0.0.0", license="unspecified"):
    """A manifest from an MCP ``tools/list`` result (``{"tools": [...]}`` or the list itself)."""
    tools = tools.get("tools", []) if isinstance(tools, dict) else tools
    names = sorted(t["name"] for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str))
    return {"schema": SCHEMA_ID, "id": "mcp." + slug(server_name, "server"), "name": f"MCP {server_name}"[:120], "version": version,
            "category": "tool_server", "mechanism": "mcp", "description": f"{len(names)} tool(s): " + ", ".join(names[:20]),
            "source": {"origin": "mcp", "license": license}, "auth": {"scheme": "none"},
            "capabilities": {"L1": {"supported": bool(names), "notes": "tool calls are observed through traces; tools are not invoked by AgentFabric"}}}


def validate_catalog(entries):
    """Validate a list of manifests. Returns per-entry results and the schema-valid count; duplicate ids are reported."""
    results, seen = [], {}
    for index, entry in enumerate(entries):
        problems = validate(entry)
        entry_id = entry.get("id") if isinstance(entry, dict) else None
        if entry_id in seen:
            problems = problems + [{"path": "id", "code": "duplicate_id", "message": f"Same id as entry {seen[entry_id]}"}]
        elif entry_id:
            seen[entry_id] = index
        results.append({"index": index, "id": entry_id, "valid": not problems, "problems": problems})
    return {"entries": results, "total": len(results), "schema_valid": sum(1 for r in results if r["valid"])}
