"""python -m agentfabric.settle --db debts.db --debt refund=order_id -- your-mcp-server ..."""

import argparse

from . import Settler
from .mcp_proxy import Proxy


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m agentfabric.settle", description="Settle each debt once, in front of any MCP stdio server.")
    p.add_argument("--db", required=True, help="shared by every agent that may act on the same debts")
    p.add_argument("--debt", action="append", required=True, metavar="TOOL=FIELD[,FIELD]", help="the arguments that name what is owed; repeatable")
    p.add_argument("--dedupes", action="append", default=[], metavar="TOOL", help="this tool's server honours the key; repeatable")
    p.add_argument("--timeout", type=float, default=60.0)
    p.add_argument("server", nargs="+", help="after --, the MCP server's command")
    a = p.parse_args(argv)
    debts = {}
    for item in a.debt:
        tool, _, fields = item.partition("=")
        names = [f for f in fields.split(",") if f]
        if not tool or not names:
            p.error("--debt needs TOOL=FIELD")
        debts[tool] = names
    try:
        return Proxy(Settler(a.db), debts, a.server, dedupes=a.dedupes, timeout=a.timeout).run()
    except (ValueError, OSError) as exc:
        p.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
