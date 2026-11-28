"""Declarative, local capabilities for schema-v2 workflow dispatch."""

from copy import deepcopy
from functools import partial

from .codec import canonical, identifier
from .errors import ValidationError
from .mcp_stdio import trusted_stdio


class LocalCapabilities:
    """Trusted host configuration. A grant binds one namespace to one tool version."""

    _types = {"integer": int, "string": str, "boolean": bool}

    def __init__(self, rules):
        self._rules = {}
        self._tools = {}
        if type(rules) is not list or len(rules) > 256:
            raise ValidationError("Expected at most 256 capability rules")
        for rule in rules:
            if type(rule) is not dict or rule.keys() != {"principal", "tool", "version", "effect"}:
                raise ValidationError("Invalid capability rule fields")
            key = tuple(identifier(rule[name], name) for name in ("principal", "tool", "version"))
            if key in self._rules or rule["effect"] not in ("allow", "deny"):
                raise ValidationError("Duplicate binding or invalid rule effect")
            self._rules[key] = rule["effect"]

    def register(self, name, version, kind, schema, handler):
        key = (identifier(name), identifier(version))
        if key in self._tools or kind not in ("pure", "effect") or not callable(handler):
            raise ValidationError("Invalid or duplicate local adapter")
        if type(schema) is not dict or len(schema) > 32:
            raise ValidationError("Expected at most 32 required argument fields")
        for field, field_type in schema.items():
            identifier(field)
            if kind == "effect" and field == "effect_key":
                raise ValidationError("Effect identity is reserved host metadata")
            if type(field_type) is not str or field_type not in self._types:
                raise ValidationError("Invalid argument field type")
        self._tools[key] = kind, dict(schema), handler

    def register_stdio(self, name, version, kind, schema, *, argv, peer_tool, timeout=5):
        """Bind an operator-selected local executable and MCP tool to one capability."""
        self.register(name, version, kind, schema, trusted_stdio(argv, peer_tool, timeout))

    def _prepare(self, namespace, step):
        key = (step["tool"], step["version"])
        binding = self._tools.get(key)
        if self._rules.get((namespace, *key)) != "allow" or not binding or binding[0] != step["kind"]:
            return None
        _, schema, handler = binding
        args = step["args"]
        if type(args) is not dict or args.keys() != schema.keys():
            return None
        if any(type(args[k]) is not self._types[t] for k, t in schema.items()):
            return None
        try:
            canonical(args, max_bytes=4096)
        except ValidationError:
            return None
        return partial(handler, deepcopy(args))
