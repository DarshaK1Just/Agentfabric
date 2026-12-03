"""Small shared helpers: ids, time, canonical hashing, secret redaction."""

import hashlib
import json
import re
import secrets
import os
import time
from datetime import datetime, timezone


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now_ts():
    return time.time()


def new_id(prefix):
    return f"{prefix}_{secrets.token_hex(8)}"


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_json(value):
    return hashlib.sha256(canonical_json(value).encode("ascii")).hexdigest()


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_SECRET_KEY = re.compile(r"(authorization|api[_-]?key|password|passwd|secret|token|credential|cookie)", re.I)
# A numeric LLM usage counter (gen_ai.usage.input_tokens, llm.token_count.prompt, max_tokens ...) is a count, not a credential.
# Only a plural "tokens" / "token_count" key holding a number is exempt; "token", "access_token" etc. stay redacted.
_COUNTER_KEY = re.compile(r"(?:^|[._-])(?:\w*_)?tokens$|token_count(?:[._-]\w+)?$", re.I)
_SECRET_VALUE = re.compile(r"(afk_[A-Za-z0-9_]{8,}|sk-[A-Za-z0-9]{16,}|Bearer\s+[A-Za-z0-9._~+/=-]{12,})")
REDACTED = "[REDACTED]"


def redact(value, _depth=0):
    """Return ``(clean, changed)`` with secret-looking keys and values removed."""
    if _depth > 24:
        return REDACTED, True
    changed = False
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            if isinstance(key, str) and _SECRET_KEY.search(key) and not (
                    _COUNTER_KEY.search(key) and isinstance(item, (int, float, str)) and not isinstance(item, bool)
                    and re.fullmatch(r"\d{1,12}", str(item))):
                clean[key] = REDACTED
                changed = True
            else:
                clean[key], inner = redact(item, _depth + 1)
                changed = changed or inner
        return clean, changed
    if isinstance(value, list):
        out = []
        for item in value:
            cleaned, inner = redact(item, _depth + 1)
            out.append(cleaned)
            changed = changed or inner
        return out, changed
    if isinstance(value, str) and _SECRET_VALUE.search(value):
        return _SECRET_VALUE.sub(REDACTED, value), True
    return value, False


def failpoint(name):
    """Fault-injection hook for crash tests: hard-exits the process when AGENTFABRIC_FAILPOINT equals ``name``.
    Inert (a dict lookup) unless that environment variable is set, which only the test harness does."""
    if os.environ.get("AGENTFABRIC_FAILPOINT") == name:
        os._exit(137)
