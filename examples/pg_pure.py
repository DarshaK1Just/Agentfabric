"""Developer entry points for a pure workflow on a provisioned local PostgreSQL DB."""
import argparse
import json
import os

from agentfabric import Runtime, ToolRegistry
from agentfabric.postgres import PostgresStore


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("init", "submit", "worker", "worker-next", "inspect"))
    parser.add_argument("namespace", nargs="?", default="demo")
    parser.add_argument("run_id", nargs="?")
    args = parser.parse_args()
    dsn = os.environ["AGENTFABRIC_S02_DSN"]
    if args.action == "init":
        PostgresStore.initialize(dsn)
        return
    if args.action == "worker-next" and args.run_id is not None:
        parser.error("worker-next selects the run ID")
    key = args.namespace, args.run_id or "pure-1"
    store = PostgresStore(dsn)
    tools = ToolRegistry()
    if args.action in ("worker", "worker-next"):
        tools.register("double", "1", "pure", lambda ctx: ctx.inputs["n"] * 2)
    with Runtime.from_store(store, tools) as runtime:
        if args.action == "submit":
            definition = {"schema_version": 1, "name": "math", "version": "1",
                          "steps": [{"id": "a", "tool": "double", "version": "1", "kind": "pure"}]}
            state = runtime.submit(*key, definition, {"n": 21})
        elif args.action == "worker-next":
            claim = store.claim_next(args.namespace, 30)
            state = runtime.run(*claim[:2]) if claim else None
        elif args.action == "worker":
            if store.claim(*key, 30) is None:
                parser.exit(1, "Run is absent, terminal or currently owned\n")
            state = runtime.run(*key)
        else:
            state = runtime.replay(*key, use_checkpoint=False)
        print(json.dumps(state, sort_keys=True))


if __name__ == "__main__":
    main()
