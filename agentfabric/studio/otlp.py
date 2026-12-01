"""OTLP/HTTP trace ingestion: protobuf and JSON decoding plus normalization to Studio events.

Dependency-free on purpose (a small, bounded protobuf wire decoder) so the server never imports
untrusted-input parsing libraries it does not control. The decoder is validated against the real
OpenTelemetry exporter in the test suite.

Normalization is *versioned* (``NORMALIZATION``): GenAI semantic conventions are still evolving, so
unknown attributes are preserved (bounded and redacted) instead of being interpreted. Prompt and
completion *content* is never stored unless ``store_content`` is enabled.
"""

import json
import struct
import zlib

from .util import canonical_json, redact

NORMALIZATION = "otlp-genai/v1"
MAX_DECOMPRESSED = 4 * 1024 * 1024
MAX_SPANS = 1000
MAX_ATTRS = 128
MAX_STRING = 2000
MAX_DEPTH = 4

CONTENT_KEYS = (
    "gen_ai.prompt", "gen_ai.completion", "gen_ai.input.messages", "gen_ai.output.messages",
    "gen_ai.system_instructions", "llm.prompts", "llm.completions",
)
LLM_OPERATIONS = {"chat", "text_completion", "generate_content", "embeddings"}


class OtlpError(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


# ------------------------------------------------------------------ protobuf wire decoding
def _varint(buf, pos):
    result = shift = 0
    while True:
        if pos >= len(buf) or shift > 63:
            raise OtlpError("malformed_protobuf")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def _fields(buf):
    """Yield ``(field_number, wire_type, value)``; value is int for varint/fixed, bytes otherwise."""
    pos = 0
    while pos < len(buf):
        key, pos = _varint(buf, pos)
        number, wire = key >> 3, key & 7
        if number == 0:
            raise OtlpError("malformed_protobuf")
        if wire == 0:
            value, pos = _varint(buf, pos)
        elif wire == 1:
            if pos + 8 > len(buf):
                raise OtlpError("malformed_protobuf")
            value, pos = struct.unpack_from("<Q", buf, pos)[0], pos + 8
        elif wire == 2:
            length, pos = _varint(buf, pos)
            if pos + length > len(buf):
                raise OtlpError("malformed_protobuf")
            value, pos = bytes(buf[pos:pos + length]), pos + length
        elif wire == 5:
            if pos + 4 > len(buf):
                raise OtlpError("malformed_protobuf")
            value, pos = struct.unpack_from("<I", buf, pos)[0], pos + 4
        else:
            raise OtlpError("malformed_protobuf")
        yield number, wire, value


def _signed64(value):
    return value - (1 << 64) if value >= (1 << 63) else value


def _text(raw):
    return raw.decode("utf-8", "replace")[:MAX_STRING]


def _any_value(raw, depth=0):
    if depth > MAX_DEPTH:
        return "[nested too deeply]"
    for number, wire, value in _fields(raw):
        if number == 1 and wire == 2:
            return _text(value)
        if number == 2 and wire == 0:
            return bool(value)
        if number == 3 and wire == 0:
            return _signed64(value)
        if number == 4 and wire == 1:
            return struct.unpack("<d", struct.pack("<Q", value))[0]
        if number == 5 and wire == 2:
            return [_any_value(v, depth + 1) for n, w, v in _fields(value) if n == 1 and w == 2][:64]
        if number == 6 and wire == 2:
            return _attributes([v for n, w, v in _fields(value) if n == 1 and w == 2], depth + 1)
        if number == 7 and wire == 2:
            return f"[{len(value)} bytes]"
    return None


def _attributes(key_values, depth=0):
    out = {}
    for raw in key_values[:MAX_ATTRS]:
        key, value = None, None
        for number, wire, item in _fields(raw):
            if number == 1 and wire == 2:
                key = _text(item)
            elif number == 2 and wire == 2:
                value = _any_value(item, depth)
        if key is not None:
            out[key] = value
    return out


def _decode_span(raw, resource, scope):
    span = {"trace_id": "", "span_id": "", "parent_span_id": "", "name": "", "kind": 0, "start_ns": 0, "end_ns": 0,
            "status_code": 0, "status_message": "", "events": [], "resource": resource, "scope": scope}
    attrs = []
    for number, wire, value in _fields(raw):
        if number == 1 and wire == 2:
            span["trace_id"] = value.hex()
        elif number == 2 and wire == 2:
            span["span_id"] = value.hex()
        elif number == 4 and wire == 2:
            span["parent_span_id"] = value.hex()
        elif number == 5 and wire == 2:
            span["name"] = _text(value)
        elif number == 6 and wire == 0:
            span["kind"] = value
        elif number == 7 and wire == 1:
            span["start_ns"] = value
        elif number == 8 and wire == 1:
            span["end_ns"] = value
        elif number == 9 and wire == 2:
            attrs.append(value)
        elif number == 11 and wire == 2 and len(span["events"]) < 64:
            event = {"time_ns": 0, "name": "", "attributes": {}}
            ev_attrs = []
            for n, w, v in _fields(value):
                if n == 1 and w == 1:
                    event["time_ns"] = v
                elif n == 2 and w == 2:
                    event["name"] = _text(v)
                elif n == 3 and w == 2:
                    ev_attrs.append(v)
            event["attributes"] = _attributes(ev_attrs)
            span["events"].append(event)
        elif number == 15 and wire == 2:
            for n, w, v in _fields(value):
                if n == 2 and w == 2:
                    span["status_message"] = _text(v)
                elif n == 3 and w == 0:
                    span["status_code"] = v
    span["attributes"] = _attributes(attrs)
    return span


def decode_protobuf(data):
    spans = []
    for number, wire, resource_spans in _fields(data):
        if number != 1 or wire != 2:
            continue
        resource, scope_blocks = {}, []
        for n, w, v in _fields(resource_spans):
            if n == 1 and w == 2:
                resource = _attributes([x for nn, ww, x in _fields(v) if nn == 1 and ww == 2])
            elif n == 2 and w == 2:
                scope_blocks.append(v)
        for block in scope_blocks:
            scope, raw_spans = "", []
            for n, w, v in _fields(block):
                if n == 1 and w == 2:
                    scope = next((_text(x) for nn, ww, x in _fields(v) if nn == 1 and ww == 2), "")
                elif n == 2 and w == 2:
                    raw_spans.append(v)
            for raw in raw_spans:
                spans.append(_decode_span(raw, resource, scope))
                if len(spans) > MAX_SPANS:
                    raise OtlpError("too_many_spans", 413)
    return spans


# ------------------------------------------------------------------ OTLP/JSON decoding
def _json_value(node, depth=0):
    if not isinstance(node, dict) or depth > MAX_DEPTH:
        return None
    if "stringValue" in node:
        return str(node["stringValue"])[:MAX_STRING]
    if "boolValue" in node:
        return bool(node["boolValue"])
    if "intValue" in node:
        try:
            return int(node["intValue"])
        except (TypeError, ValueError):
            return None
    if "doubleValue" in node:
        return node["doubleValue"] if isinstance(node["doubleValue"], (int, float)) else None
    if "arrayValue" in node:
        return [_json_value(v, depth + 1) for v in (node["arrayValue"].get("values") or [])][:64]
    if "kvlistValue" in node:
        return _json_attributes(node["kvlistValue"].get("values") or [], depth + 1)
    if "bytesValue" in node:
        return "[bytes]"
    return None


def _json_attributes(items, depth=0):
    out = {}
    for item in (items or [])[:MAX_ATTRS]:
        if isinstance(item, dict) and isinstance(item.get("key"), str):
            out[item["key"][:200]] = _json_value(item.get("value") or {}, depth)
    return out


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def decode_json(data):
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError):
        raise OtlpError("malformed_json") from None
    if not isinstance(doc, dict):
        raise OtlpError("malformed_json")
    spans = []
    for rs in doc.get("resourceSpans") or []:
        resource = _json_attributes((rs.get("resource") or {}).get("attributes"))
        for ss in rs.get("scopeSpans") or []:
            scope = str((ss.get("scope") or {}).get("name", ""))[:MAX_STRING]
            for raw in ss.get("spans") or []:
                status = raw.get("status") or {}
                code = status.get("code", 0)
                code = {"STATUS_CODE_UNSET": 0, "STATUS_CODE_OK": 1, "STATUS_CODE_ERROR": 2}.get(code, code)
                spans.append({
                    "trace_id": str(raw.get("traceId", "")).lower(), "span_id": str(raw.get("spanId", "")).lower(),
                    "parent_span_id": str(raw.get("parentSpanId", "")).lower(), "name": str(raw.get("name", ""))[:MAX_STRING],
                    "kind": _int(raw.get("kind")), "start_ns": _int(raw.get("startTimeUnixNano")),
                    "end_ns": _int(raw.get("endTimeUnixNano")), "attributes": _json_attributes(raw.get("attributes")),
                    "status_code": _int(code), "status_message": str(status.get("message", ""))[:MAX_STRING],
                    "events": [{"time_ns": _int(e.get("timeUnixNano")), "name": str(e.get("name", ""))[:MAX_STRING],
                                "attributes": _json_attributes(e.get("attributes"))} for e in (raw.get("events") or [])[:64]],
                    "resource": resource, "scope": scope})
                if len(spans) > MAX_SPANS:
                    raise OtlpError("too_many_spans", 413)
    return spans


def decode(body, content_type, content_encoding=None):
    """Decode a request body into normalized spans. Decompression is bounded."""
    if content_encoding in ("gzip", "deflate"):
        try:
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS if content_encoding == "gzip" else zlib.MAX_WBITS)
            body = decompressor.decompress(body, MAX_DECOMPRESSED + 1)
            if len(body) > MAX_DECOMPRESSED or decompressor.unconsumed_tail:
                raise OtlpError("decompressed_too_large", 413)
        except zlib.error:
            raise OtlpError("malformed_compression") from None
    elif content_encoding not in (None, "", "identity"):
        raise OtlpError("unsupported_encoding", 415)
    kind = (content_type or "").split(";")[0].strip().lower()
    if kind == "application/x-protobuf":
        return decode_protobuf(body)
    if kind == "application/json":
        return decode_json(body)
    raise OtlpError("unsupported_content_type", 415)


# ------------------------------------------------------------------ normalization to Studio events
def _iso(ns):
    from datetime import datetime, timezone
    seconds, nanos = divmod(max(ns, 0), 1_000_000_000)
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{nanos // 1_000_000:03d}Z"


def _classify(span):
    attrs = span["attributes"]
    operation = str(attrs.get("gen_ai.operation.name", ""))
    if operation == "execute_tool" or "gen_ai.tool.name" in attrs or span["name"].startswith("execute_tool"):
        return "tool"
    if operation in LLM_OPERATIONS or "gen_ai.system" in attrs or "gen_ai.provider.name" in attrs:
        return "llm"
    return "span"


MAX_ATTR_BYTES = 12_000


def _clean_attributes(attrs, store_content):
    out = {}
    for key, value in attrs.items():
        if not store_content and any(key == k or key.startswith(k + ".") for k in CONTENT_KEYS):
            out[key] = "[content not stored]"
        else:
            out[key] = value
    cleaned, _ = redact(out)
    if len(canonical_json(cleaned)) > MAX_ATTR_BYTES:
        # Never let one chatty span reject a whole batch: keep a bounded summary and say so.
        return {"_truncated": True, "attribute_count": len(cleaned), "keys": sorted(cleaned)[:20]}
    return cleaned


def _error_info(span):
    for event in span["events"]:
        if event["name"] == "exception":
            return (str(event["attributes"].get("exception.type", "Exception"))[:200],
                    str(event["attributes"].get("exception.message", span["status_message"]))[:500])
    return ("SpanError", span["status_message"][:500])


def to_events(spans, *, store_content=False):
    """Map spans to ingest events. Every ``event_id`` is derived from ids in the trace, so retries are idempotent."""
    events = []
    for span in spans:
        if len(span["trace_id"]) != 32 or len(span["span_id"]) != 16 or not span["start_ns"]:
            continue
        agent = str(span["resource"].get("service.name") or "unknown-service")[:128]
        revision = span["resource"].get("agentfabric.revision") or span["resource"].get("service.version")
        base = {"execution_id": f"otlp:{span['trace_id']}", "agent": agent}
        if revision:
            base["revision"] = str(revision)[:128]
        kind = _classify(span)
        descriptor = {"source": "otlp", "normalization": NORMALIZATION, "span": span["name"], "span_kind": kind,
                      "span_id": span["span_id"], "parent_span_id": span["parent_span_id"] or None,
                      "scope": span["scope"], "attributes": _clean_attributes(span["attributes"], store_content)}
        failed = span["status_code"] == 2
        root = not span["parent_span_id"]
        sid = span["span_id"]
        if root:
            events.append({**base, "event_id": f"{sid}:exec-start", "kind": "execution_started",
                           "occurred_at": _iso(span["start_ns"]), "payload": {**descriptor, "phase": "root_span_start"}})
        events.append({**base, "event_id": f"{sid}:start", "kind": "tool_call", "occurred_at": _iso(span["start_ns"]),
                       "payload": {**descriptor, "phase": "span_start"}})
        end = span["end_ns"] or span["start_ns"]
        events.append({**base, "event_id": f"{sid}:end", "kind": "tool_result", "occurred_at": _iso(end),
                       "payload": {**descriptor, "phase": "span_end", "status": "error" if failed else "ok" if span["status_code"] == 1 else "unset",
                                   "duration_ms": round(max(end - span["start_ns"], 0) / 1e6, 3)}})
        if failed:
            etype, message = _error_info(span)
            events.append({**base, "event_id": f"{sid}:error", "kind": "error", "occurred_at": _iso(end),
                           "payload": {"source": "otlp", "normalization": NORMALIZATION, "span": span["name"],
                                       "span_id": sid, "type": etype, "message": message}})
        if root:
            events.append({**base, "event_id": f"{sid}:exec-end", "kind": "execution_finished", "occurred_at": _iso(end),
                           "payload": {"source": "otlp", "normalization": NORMALIZATION, "phase": "root_span_end",
                                       "status": "failed" if failed else "succeeded", "span": span["name"]}})
    # Deterministic order inside a batch: by time, starts before ends. Arrival order is kept by the server.
    order = {"execution_started": 0, "tool_call": 1, "tool_result": 2, "error": 3, "execution_finished": 4}
    events.sort(key=lambda e: (e["occurred_at"], order[e["kind"]]))
    return events


def empty_response(content_type):
    """A valid, empty ExportTraceServiceResponse in the request's encoding."""
    return (b"{}", "application/json") if content_type.split(";")[0].strip().lower() == "application/json" \
        else (b"", "application/x-protobuf")
