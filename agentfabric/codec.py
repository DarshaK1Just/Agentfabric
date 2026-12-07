"""Strict canonical JSON and versioned workflow definitions.

Public values are bounded independently. Internal journal envelopes may opt out
of the byte bound while retaining the strict JSON and depth checks.
"""

import hashlib
import json
import math
import re

from .errors import ValidationError


_IDENTIFIER = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_DEFINITION_FIELDS = {"schema_version", "name", "version", "steps"}
_STEP_REQUIRED = {"id", "tool", "version", "kind"}


def _chunks(value, depth, max_depth):
    """Yield exact canonical JSON while validating one occurrence at a time.

    This intentionally visits repeated references repeatedly: JSON serializes a
    tree, not a Python object graph.  The caller applies the byte limit to each
    emitted token, so a shared child cannot first expand into a huge string.
    """
    value_type = type(value)
    if value_type is str:
        if _SURROGATE.search(value):
            raise ValidationError("JSON strings must contain Unicode scalar values")
        yield json.encoder.encode_basestring_ascii(value)
        return
    if value is None:
        yield "null"
        return
    if value_type is bool:
        yield "true" if value else "false"
        return
    if value_type is int:
        yield str(value)
        return
    if value_type is float:
        if not math.isfinite(value):
            raise ValidationError("JSON numbers must be finite")
        yield repr(value)
        return
    if value_type not in (dict, list):
        raise ValidationError("Unsupported JSON value type")
    if depth >= max_depth:
        raise ValidationError("JSON nesting exceeds the supported depth")
    if value_type is list:
        yield "["
        for index, item in enumerate(value):
            if index:
                yield ","
            yield from _chunks(item, depth + 1, max_depth)
        yield "]"
        return
    if any(type(key) is not str for key in value):
        raise ValidationError("JSON object keys must be strings")
    if any(_SURROGATE.search(key) for key in value):
        raise ValidationError("JSON keys must contain Unicode scalar values")
    yield "{"
    for index, key in enumerate(sorted(value)):
        if index:
            yield ","
        yield json.encoder.encode_basestring_ascii(key)
        yield ":"
        yield from _chunks(value[key], depth + 1, max_depth)
    yield "}"


def canonical(value, *, max_bytes=1048576, max_depth=64):
    """Return deterministic ASCII JSON, rejecting unsupported Python values.

    Numbers retain Python's JSON representation, so ``1`` and ``1.0`` have
    distinct identities. ``max_bytes=None`` is reserved for trusted aggregate
    state and journal envelopes, whose constituent user values were validated.
    """
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise ValidationError("Invalid JSON byte limit")
    if type(max_depth) is not int or max_depth < 0:
        raise ValidationError("Invalid JSON depth limit")
    try:
        parts, size = [], 0
        for chunk in _chunks(value, 0, max_depth):
            size += len(chunk)
            if max_bytes is not None and size > max_bytes:
                raise ValidationError("Serialized JSON exceeds the supported size")
            parts.append(chunk)
        encoded = "".join(parts)
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ValidationError("Value cannot be serialized as strict JSON") from None
    return encoded


def clone(value):
    """Validate a public JSON value and return a detached copy."""
    return json.loads(canonical(value))


def digest(value):
    """Hash canonical JSON, including already validated aggregate snapshots."""
    return hashlib.sha256(canonical(value, max_bytes=None, max_depth=80).encode("ascii")).hexdigest()


def identifier(value, label="identifier"):
    """Validate an ASCII name used for namespace, run, step, or tool identity."""
    if type(value) is not str or _IDENTIFIER.fullmatch(value) is None:
        raise ValidationError(f"Invalid {label}")
    return value


def validate_definition(value):
    """Return a detached normalized sequential workflow definition."""
    canonical(value)
    if type(value) is not dict or set(value) != _DEFINITION_FIELDS:
        raise ValidationError("Definition has invalid fields")
    if type(value["schema_version"]) is not int or value["schema_version"] not in (1, 2):
        raise ValidationError("Unsupported definition schema version")
    identifier(value["name"], "workflow name")
    identifier(value["version"], "workflow version")
    steps = value["steps"]
    if type(steps) is not list or not 1 <= len(steps) <= 256:
        raise ValidationError("Definition must contain between 1 and 256 steps")
    normalized_steps = []
    seen = set()
    for step in steps:
        if (type(step) is not dict or not _STEP_REQUIRED <= set(step)
                or set(step) - (_STEP_REQUIRED | {"args"})):
            raise ValidationError("Step has invalid fields")
        step_id = identifier(step["id"], "step ID")
        identifier(step["tool"], "tool name")
        identifier(step["version"], "tool version")
        if type(step["kind"]) is not str or step["kind"] not in ("pure", "effect"):
            raise ValidationError("Step kind must be pure or effect")
        if step_id in seen:
            raise ValidationError("Step IDs must be unique")
        seen.add(step_id)
        normalized_steps.append({
            "id": step_id, "tool": step["tool"], "version": step["version"],
            "kind": step["kind"], "args": step.get("args", {}),
        })
    return clone({
        "schema_version": value["schema_version"], "name": value["name"], "version": value["version"],
        "steps": normalized_steps,
    })
