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


def _validate_json(value, depth, max_depth):
    if depth > max_depth:
        raise ValidationError("JSON nesting exceeds the supported depth")
    value_type = type(value)
    if value_type is str:
        if _SURROGATE.search(value):
            raise ValidationError("JSON strings must contain Unicode scalar values")
        return
    if value is None or value_type in (bool, int):
        return
    if value_type is float:
        if not math.isfinite(value):
            raise ValidationError("JSON numbers must be finite")
        return
    if value_type not in (dict, list):
        raise ValidationError("Unsupported JSON value type")
    if depth >= max_depth:
        raise ValidationError("JSON nesting exceeds the supported depth")
    if value_type is dict:
        if any(type(key) is not str for key in value):
            raise ValidationError("JSON object keys must be strings")
        if any(_SURROGATE.search(key) for key in value):
            raise ValidationError("JSON keys must contain Unicode scalar values")
        values = value.values()
    else:
        values = value
    for item in values:
        _validate_json(item, depth + 1, max_depth)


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
        _validate_json(value, 0, max_depth)
        encoded = json.dumps(value, ensure_ascii=True, allow_nan=False,
                             sort_keys=True, separators=(",", ":"))
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ValidationError("Value cannot be serialized as strict JSON") from None
    if max_bytes is not None and len(encoded) > max_bytes:
        raise ValidationError("Serialized JSON exceeds the supported size")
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
    """Return a detached normalized schema-v1 sequential workflow definition."""
    canonical(value)
    if type(value) is not dict or set(value) != _DEFINITION_FIELDS:
        raise ValidationError("Definition has invalid fields")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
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
        "schema_version": 1, "name": value["name"], "version": value["version"],
        "steps": normalized_steps,
    })
