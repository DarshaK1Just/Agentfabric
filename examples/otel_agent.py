"""A separately implemented agent instrumented ONLY with OpenTelemetry (no AgentFabric SDK).

It really executes its tools against a local SQLite order store and exports standard OTLP/HTTP traces,
configured with the standard environment variables:

    OTEL_SERVICE_NAME=support-agent-otel
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://127.0.0.1:8787/v1/otlp/v1/traces

That route stores native trace observations (never business authority). To also project a single-agent trace into
legacy execution events and incidents, export to /v1/otlp/legacy/v1/traces instead (docs/native-telemetry-contract.md).
    OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <ingest token>"
    python -m examples.otel_agent

Requires: pip install opentelemetry-sdk opentelemetry-exporter-otlp-proto-http
"""
import json
import os
import sqlite3
import sys
import tempfile

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Status, StatusCode

ORDERS = {"A-100": ("shipped", 4200), "A-101": ("delivered", 1900), "A-102": ("processing", 7300)}


def build_tracer():
    resource = Resource.create({"service.version": os.environ.get("AGENT_VERSION", "otel-v1")})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    return provider, trace.get_tracer("examples.otel_agent")


def tool(tracer, name, fn, arguments=None, **attrs):
    with tracer.start_as_current_span(f"execute_tool {name}") as span:
        span.set_attribute("gen_ai.operation.name", "execute_tool")
        span.set_attribute("gen_ai.tool.name", name)
        # Recording arguments and results is what makes a failure reproducible later (recorded-response substitution).
        span.set_attribute("gen_ai.tool.call.arguments", json.dumps(arguments or {}))
        for key, value in attrs.items():
            span.set_attribute(key, value)
        try:
            result = fn()
            span.set_attribute("gen_ai.tool.call.result", json.dumps(result, default=list))
            return result
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            raise


def handle_ticket(tracer, db, ticket):
    with tracer.start_as_current_span("support_agent.handle_ticket") as root:
        root.set_attribute("ticket.id", ticket["id"])
        # Content attributes AgentFabric must not store by default, and a secret it must redact.
        root.set_attribute("gen_ai.prompt.0.content", "Customer says: please refund my order")
        root.set_attribute("http.request.header.authorization", "Bearer should-never-be-stored-1234567890")
        try:
            row = tool(tracer, "lookup_order", lambda: db.execute(
                "SELECT status, amount FROM orders WHERE id=?", (ticket["order_id"],)).fetchone() or _missing(ticket),
                arguments={"order_id": ticket["order_id"]})
            if ticket["refund"]:
                def refund():
                    if row[0] == "processing":
                        raise RuntimeError("cannot refund an order that is still processing")
                    db.execute("INSERT INTO refunds(order_id, amount) VALUES (?,?)", (ticket["order_id"], row[1]))
                    db.commit()
                tool(tracer, "issue_refund", refund, arguments={"order_id": ticket["order_id"]}, **{"order.amount": row[1]})
            return "succeeded"
        except Exception as exc:
            root.record_exception(exc)
            root.set_status(Status(StatusCode.ERROR, str(exc)))
            return "failed"


def _missing(ticket):
    raise LookupError(f"order {ticket['order_id']} not found")


def main():
    provider, tracer = build_tracer()
    with tempfile.TemporaryDirectory() as tmp:
        db = sqlite3.connect(os.path.join(tmp, "orders.db"))
        db.execute("CREATE TABLE orders(id TEXT PRIMARY KEY, status TEXT, amount INTEGER)")
        db.execute("CREATE TABLE refunds(id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, amount INTEGER)")
        db.executemany("INSERT INTO orders VALUES (?,?,?)", [(k, v[0], v[1]) for k, v in ORDERS.items()])
        for ticket in [{"id": "T-1", "order_id": "A-100", "refund": True},
                       {"id": "T-2", "order_id": "A-101", "refund": False},
                       {"id": "T-3", "order_id": "A-102", "refund": True},
                       {"id": "T-4", "order_id": "A-999", "refund": False}]:
            print(ticket["id"], handle_ticket(tracer, db, ticket))
    provider.shutdown()  # flushes the batch exporter
    return 0


if __name__ == "__main__":
    sys.exit(main())
