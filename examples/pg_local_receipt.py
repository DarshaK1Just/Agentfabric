"""Exercise one explicitly enabled local receipt workflow in a disposable database."""
import argparse
import json
import os
from pathlib import Path

from agentfabric import Runtime, ToolRegistry
from agentfabric.postgres import PostgresStore
from examples.durable_demo import _apply_provider_effect, _initialize_ledger


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init-ledger", "submit", "worker"))
    parser.add_argument("ledger", type=Path)
    parser.add_argument("namespace")
    parser.add_argument("run_id")
    args = parser.parse_args()
    if args.action == "init-ledger":
        args.ledger.touch(exist_ok=False)
        _initialize_ledger(args.ledger)
        return
    if not args.ledger.is_file():
        parser.error("Initialize the local receipt ledger first")
    store = PostgresStore(os.environ["AGENTFABRIC_S02_DSN"], synthetic_effects=True)
    tools = ToolRegistry()
    tools.register("local-receipt", "1", "effect", lambda ctx: _apply_provider_effect(args.ledger, ctx))
    key = args.namespace, args.run_id
    with Runtime.from_store(store, tools) as runtime:
        if args.action == "submit":
            state = runtime.submit(*key, {
                "schema_version": 1, "name": "receipt", "version": "1",
                "steps": [{"id": "emit", "tool": "local-receipt", "version": "1", "kind": "effect"}],
            }, {"amount": 17})
        else:
            if store.claim(*key, 30) is None:
                parser.exit(1, "No eligible named run\n")
            state = runtime.run(*key)
    print(json.dumps(state, sort_keys=True))


if __name__ == "__main__":
    main()
