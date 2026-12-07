"""A separately running sample support agent that reports genuine events to Studio.

This is a *scripted* agent (no LLM): it really executes its tools against a local
SQLite order store, and every event it sends reflects something that actually ran,
including a real tool failure. Studio can observe it; it cannot replay or control it.

    python -m examples.sample_agent --studio-url http://127.0.0.1:3000/api/af --token-env AGENTFABRIC_INGEST_TOKEN
"""

import argparse
import os
import sqlite3
import sys
import tempfile
import time
import uuid

from agentfabric.sdk import StudioClient, StudioError

ORDERS = {"A-100": ("shipped", 4200), "A-101": ("delivered", 1900), "A-102": ("processing", 7300)}


class OrderStore:
    """The agent's own tools operate on a real, local SQLite database."""

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, status TEXT, amount INTEGER)")
        self.db.execute("CREATE TABLE IF NOT EXISTS refunds(id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, amount INTEGER)")
        self.db.executemany("INSERT OR IGNORE INTO orders VALUES (?,?,?)", [(k, v[0], v[1]) for k, v in ORDERS.items()])
        self.db.commit()

    def lookup_order(self, order_id):
        row = self.db.execute("SELECT status, amount FROM orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise LookupError(f"order {order_id} not found")
        return {"order_id": order_id, "status": row[0], "amount": row[1]}

    def issue_refund(self, order_id, amount):
        order = self.lookup_order(order_id)
        if order["status"] == "processing":
            raise RuntimeError("cannot refund an order that is still processing")
        self.db.execute("INSERT INTO refunds(order_id, amount) VALUES (?,?)", (order_id, amount))
        self.db.commit()
        return {"refunded": amount}


def handle_ticket(client, store, ticket, revision):
    with client.execution(f"{ticket['id']}-{uuid.uuid4().hex[:6]}", agent="support-agent-sample", revision=revision) as run:
        order = ticket["order_id"]
        run.tool_call("lookup_order", {"order_id": order})
        try:
            info = store.lookup_order(order)
        except Exception as exc:
            run.error(type(exc).__name__, str(exc))
            run.finish("failed", reason="order lookup failed")
            return "failed"
        run.tool_result("lookup_order", info)
        if ticket["wants_refund"]:
            run.tool_call("issue_refund", {"order_id": order, "amount": info["amount"]})
            try:
                run.tool_result("issue_refund", store.issue_refund(order, info["amount"]))
            except Exception as exc:
                run.error(type(exc).__name__, str(exc))
                run.finish("failed", reason="refund failed")
                return "failed"
        run.finish("succeeded")
        return "succeeded"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studio-url", required=True)
    parser.add_argument("--token-env", default="AGENTFABRIC_INGEST_TOKEN")
    parser.add_argument("--revision", default="sample-v1")
    parser.add_argument("--interval", type=float, default=0.2)
    args = parser.parse_args(argv)
    token = os.environ.get(args.token_env)
    if not token:
        print(f"set {args.token_env} to an ingest token", file=sys.stderr)
        return 2
    client = StudioClient(args.studio_url, token)
    tickets = [
        {"id": "T-1", "order_id": "A-100", "wants_refund": True},
        {"id": "T-2", "order_id": "A-101", "wants_refund": False},
        {"id": "T-3", "order_id": "A-102", "wants_refund": True},   # really fails: order still processing
        {"id": "T-4", "order_id": "A-999", "wants_refund": False},  # really fails: unknown order
    ]
    with tempfile.TemporaryDirectory() as tmp:
        store = OrderStore(os.path.join(tmp, "orders.db"))
        for ticket in tickets:
            try:
                outcome = handle_ticket(client, store, ticket, args.revision)
            except StudioError as exc:
                print(f"{ticket['id']}: studio rejected events ({exc.code})", file=sys.stderr)
                return 1
            print(f"{ticket['id']}: {outcome}")
            time.sleep(args.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
