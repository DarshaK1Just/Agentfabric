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


def _decode_link(raw):
    link = {"trace_id": "", "span_id": "", "attributes": {}}
    attrs = []
    for number, wire, value in _fields(raw):
        if number == 1 and wire == 2:
            link["trace_id"] = value.hex()
        elif number == 2 and wire == 2:
            link["span_id"] = value.hex()
        elif number == 4 and wire == 2:
            attrs.append(value)
    link["attributes"] = _attributes(attrs)
    return link


def _decode_span(raw, resource, scope, scope_version="", scope_attributes=None, resource_schema_url="", scope_schema_url=""):
    span = {"trace_id": "", "span_id": "", "parent_span_id": "", "name": "", "kind": 0, "start_ns": 0, "end_ns": 0,
            "status_code": 0, "status_message": "", "events": [], "links": [], "resource": resource, "scope": scope,
            "scope_version": scope_version, "scope_attributes": scope_attributes or {},
            "resource_schema_url": resource_schema_url, "scope_schema_url": scope_schema_url, "flags": 0}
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
        elif number == 13 and wire == 2 and len(span["links"]) < 64:
            span["links"].append(_decode_link(value))
        elif number == 16 and wire == 5:
            span["flags"] = value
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
        resource, scope_blocks, resource_schema_url = {}, [], ""
        for n, w, v in _fields(resource_spans):
            if n == 1 and w == 2:
                resource = _attributes([x for nn, ww, x in _fields(v) if nn == 1 and ww == 2])
            elif n == 2 and w == 2:
                scope_blocks.append(v)
            elif n == 3 and w == 2:
                resource_schema_url = _text(v)
        for block in scope_blocks:
            scope, scope_version, scope_attrs, scope_schema_url, raw_spans = "", "", {}, "", []
            for n, w, v in _fields(block):
                if n == 1 and w == 2:
                    scope_attrs = []
                    for nn, ww, x in _fields(v):
                        if nn == 1 and ww == 2:
                            scope = _text(x)
                        elif nn == 2 and ww == 2:
                            scope_version = _text(x)
                        elif nn == 3 and ww == 2:
                            scope_attrs.append(x)
                    scope_attrs = _attributes(scope_attrs)
                elif n == 2 and w == 2:
                    raw_spans.append(v)
                elif n == 3 and w == 2:
                    scope_schema_url = _text(v)
            for raw in raw_spans:
                spans.append(_decode_span(raw, resource, scope, scope_version, scope_attrs,
                                          resource_schema_url, scope_schema_url))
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
    if items is None:
        return out
    if not isinstance(items, list):
        raise OtlpError("malformed_json")
    for item in items[:MAX_ATTRS]:
        if not isinstance(item, dict):
            raise OtlpError("malformed_json")
        if isinstance(item.get("key"), str):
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
    if not isinstance(doc.get("resourceSpans", []), list):
        raise OtlpError("malformed_json")
    for rs in doc.get("resourceSpans") or []:
        if not isinstance(rs, dict) or not isinstance(rs.get("scopeSpans", []), list):
            raise OtlpError("malformed_json")
        resource_node = rs.get("resource") or {}
        if not isinstance(resource_node, dict):
            raise OtlpError("malformed_json")
        resource = _json_attributes(resource_node.get("attributes"))
        for ss in rs.get("scopeSpans") or []:
            if not isinstance(ss, dict) or not isinstance(ss.get("spans", []), list):
                raise OtlpError("malformed_json")
            scope_node = ss.get("scope") or {}
            if not isinstance(scope_node, dict):
                raise OtlpError("malformed_json")
            scope = str(scope_node.get("name", ""))[:MAX_STRING]
            for raw in ss.get("spans") or []:
                if not isinstance(raw, dict):
                    raise OtlpError("malformed_json")
                status = raw.get("status") or {}
                if not isinstance(status, dict):
                    raise OtlpError("malformed_json")
                event_nodes, link_nodes = raw.get("events") or [], raw.get("links") or []
                if (not isinstance(event_nodes, list) or not all(isinstance(x, dict) for x in event_nodes)
                        or not isinstance(link_nodes, list) or not all(isinstance(x, dict) for x in link_nodes)):
                    raise OtlpError("malformed_json")
                code = status.get("code", 0)
                code = {"STATUS_CODE_UNSET": 0, "STATUS_CODE_OK": 1, "STATUS_CODE_ERROR": 2}.get(code, code)
                spans.append({
                    "trace_id": str(raw.get("traceId", "")).lower(), "span_id": str(raw.get("spanId", "")).lower(),
                    "parent_span_id": str(raw.get("parentSpanId", "")).lower(), "name": str(raw.get("name", ""))[:MAX_STRING],
                    "kind": _int(raw.get("kind")), "start_ns": _int(raw.get("startTimeUnixNano")),
                    "end_ns": _int(raw.get("endTimeUnixNano")), "attributes": _json_attributes(raw.get("attributes")),
                    "status_code": _int(code), "status_message": str(status.get("message", ""))[:MAX_STRING],
                    "events": [{"time_ns": _int(e.get("timeUnixNano")), "name": str(e.get("name", ""))[:MAX_STRING],
                                "attributes": _json_attributes(e.get("attributes"))} for e in event_nodes[:64]],
                    "links": [{"trace_id": str(x.get("traceId", "")).lower(),
                               "span_id": str(x.get("spanId", "")).lower(),
                               "attributes": _json_attributes(x.get("attributes"))} for x in link_nodes[:64]],
                    "resource": resource, "scope": scope,
                    "scope_version": str(scope_node.get("version", ""))[:MAX_STRING],
                    "scope_attributes": _json_attributes(scope_node.get("attributes")),
                    "resource_schema_url": str(rs.get("schemaUrl", ""))[:MAX_STRING],
                    "scope_schema_url": str(ss.get("schemaUrl", ""))[:MAX_STRING], "flags": _int(raw.get("flags"))})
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


def export_response(content_type, rejected=0, message="invalid span observation"):
    """OTLP success or partial success; diagnostics never echo customer data."""
    if not rejected:
        return empty_response(content_type)
    if content_type.split(";")[0].strip().lower() == "application/json":
        return (json.dumps({"partialSuccess": {"rejectedSpans": str(rejected),
                                               "errorMessage": message}}).encode(), "application/json")

    def varint(value):
        out = bytearray()
        while value >= 128:
            out.append((value & 127) | 128)
            value >>= 7
        out.append(value)
        return bytes(out)

    text = message.encode()[:200]
    body = b"\x08" + varint(rejected) + b"\x12" + varint(len(text)) + text
    return b"\x0a" + varint(len(body)) + body, "application/x-protobuf"


def status_response(content_type, code):
    """Encode a bounded google.rpc.Status failure in the request's supported OTLP format."""
    message = code[:128]
    if content_type.split(";")[0].strip().lower() == "application/x-protobuf":
        raw = message.encode("utf-8")
        return b"\x12" + bytes([len(raw)]) + raw, "application/x-protobuf"
    return json.dumps({"message": message}).encode(), "application/json"
