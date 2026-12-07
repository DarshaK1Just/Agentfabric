"""An independently written LangGraph customer-support agent, used to exercise the AgentFabric adapter.

It shares no code with AgentFabric except the public callback handler. It talks to its own payments service over
HTTP; that service keeps its own SQLite ledger in the documented read-only ledger layout, which is how AgentFabric
checks what really happened without trusting the agent.

    python -m examples.langgraph_refund_agent --ledger /tmp/payments.db --buggy      # reports success on a failed refund
    python -m examples.langgraph_refund_agent --ledger /tmp/payments.db              # reports what actually happened

Set AGENTFABRIC_URL and AGENTFABRIC_INGEST_TOKEN to send telemetry to a running Studio.
"""
import argparse
import json
import os
import sqlite3
import threading
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import TypedDict

from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph


# ---------------------------------------------------------------------------- the payments service (its own system)
class PaymentsService:
    """POST /refunds {order_id, amount, key}. When ``degraded`` it answers 503 and records nothing."""

    def __init__(self, ledger_path, degraded=False):
        self.path, self.degraded = ledger_path, degraded
        with sqlite3.connect(self.path) as db:
            db.executescript("""CREATE TABLE IF NOT EXISTS effects(
                ordinal INTEGER PRIMARY KEY AUTOINCREMENT, operation TEXT NOT NULL, subject TEXT NOT NULL,
                amount INTEGER NOT NULL, effect_key TEXT, receipt_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS calls(ordinal INTEGER PRIMARY KEY AUTOINCREMENT, operation TEXT NOT NULL,
                subject TEXT NOT NULL, effect_key TEXT);""")
        service = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if service.degraded:
                    return self._send(503, {"error": "payments temporarily unavailable"})
                with sqlite3.connect(service.path) as db:
                    db.execute("INSERT INTO effects(operation,subject,amount,effect_key,receipt_json) VALUES ('refund',?,?,?,?)",
                               (body["order_id"], body["amount"], body["key"], json.dumps({"ok": True})))
                self._send(200, {"id": body["key"], "status": "succeeded"})

            def _send(self, code, payload):
                raw = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


# ---------------------------------------------------------------------------- the agent
class State(TypedDict, total=False):
    order_id: str
    amount: int
    refund_id: str
    refund_status: str
    reply: str


def build_agent(payments_url, *, buggy):
    @tool
    def issue_refund(order_id: str, amount: int) -> dict:
        """Refund an order through the payments service."""
        key = f"rf-{uuid.uuid4().hex[:10]}"
        data = json.dumps({"order_id": order_id, "amount": amount, "key": key}).encode()
        req = urllib.request.Request(payments_url + "/refunds", method="POST", data=data)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return {"ok": True, "id": key, "status": json.load(response)["status"]}
        except Exception as exc:  # the service rejected or was unreachable
            return {"ok": False, "id": key, "error": str(exc)[:120]}

    def refund(state, config):
        result = issue_refund.invoke({"order_id": state["order_id"], "amount": state["amount"]}, config)
        # The faulty revision never looks at result["ok"]; the corrected one reports what happened.
        status = "succeeded" if buggy else ("succeeded" if result["ok"] else "failed")
        return {"refund_id": result["id"], "refund_status": status}

    def reply(state):
        text = ("Your refund has been issued." if state["refund_status"] == "succeeded"
                else "I could not complete the refund; a human will follow up.")
        return {"reply": text}

    graph = StateGraph(State)
    graph.add_node("refund", refund)
    graph.add_node("reply", reply)
    graph.add_edge(START, "refund")
    graph.add_edge("refund", "reply")
    graph.add_edge("reply", END)
    return graph.compile()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ledger", required=True)
    parser.add_argument("--buggy", action="store_true")
    parser.add_argument("--degraded", action="store_true", help="make the payments service fail")
    parser.add_argument("--revision", default="dev")
    parser.add_argument("--orders", type=int, default=1)
    args = parser.parse_args()
    callbacks, client = [], None
    if os.environ.get("AGENTFABRIC_URL") and os.environ.get("AGENTFABRIC_INGEST_TOKEN"):
        from agentfabric.integrations.langgraph import AgentFabricCallbackHandler
        from agentfabric.sdk import StudioClient
        client = StudioClient(os.environ["AGENTFABRIC_URL"], os.environ["AGENTFABRIC_INGEST_TOKEN"], buffered=True)
        callbacks = [AgentFabricCallbackHandler(client, agent="langgraph-refund-agent", revision=args.revision)]
    payments = PaymentsService(args.ledger, degraded=args.degraded)
    try:
        agent = build_agent(payments.url, buggy=args.buggy)
        for n in range(args.orders):
            out = agent.invoke({"order_id": f"order-{uuid.uuid4().hex[:8]}", "amount": 4200}, config={"callbacks": callbacks})
            print(out["refund_status"], "-", out["reply"])
    finally:
        payments.close()
        if client is not None:
            client.flush()
            client.close()


if __name__ == "__main__":
    main()
