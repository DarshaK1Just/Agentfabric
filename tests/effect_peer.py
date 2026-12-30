"""A small MCP-shaped server for tests. ``refund`` appends to a file, then misbehaves as told."""

import json
import os
import sys

ledger, mode = sys.argv[1], sys.argv[2]
seen = set()
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    reply = {"jsonrpc": "2.0", "id": message["id"]}
    if message["method"] != "tools/call":
        reply["result"] = {"echo": message["method"]}
    elif message["params"]["name"] != "refund":
        reply["result"] = {"content": [{"type": "text", "text": "looked"}]}
    elif mode == "reject":
        reply["error"] = {"code": -32602, "message": "bad amount"}
    else:
        key = message["params"]["_meta"]["agentfabric.local/effectKey"]
        if mode != "dedupe-lose-first" or key not in seen:
            with open(ledger, "a") as f:
                f.write(key + "\n")
        first, _ = key not in seen, seen.add(key)
        if mode == "die":
            os._exit(1)
        if mode == "error-after":
            reply["result"] = {"content": [{"type": "text", "text": "internal error"}], "isError": True}
        elif mode == "dedupe-lose-first" and first:
            continue
        else:
            reply["result"] = {"content": [{"type": "text", "text": "refunded"}]}
    print(json.dumps(reply), flush=True)
