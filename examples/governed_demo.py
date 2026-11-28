"""Run an explicitly granted local adapter and inspect a rejected principal."""

from pathlib import Path
from tempfile import TemporaryDirectory

from agentfabric import LocalCapabilities, Runtime


def main():
    policy = LocalCapabilities([
        {"principal": "examples", "tool": "text.length", "version": "1", "effect": "allow"}
    ])
    policy.register("text.length", "1", "pure", {"text": "string"}, lambda args: len(args["text"]))
    definition = {"schema_version": 2, "name": "measure", "version": "1", "steps": [
        {"id": "length", "kind": "pure", "tool": "text.length", "version": "1",
         "args": {"text": "hello"}}
    ]}
    with TemporaryDirectory() as tmp, Runtime(Path(tmp) / "demo.db", capabilities=policy) as runtime:
        for namespace in ("examples", "guest"):
            runtime.submit(namespace, "demo", definition, {})
            state = runtime.run(namespace, "demo")
            step = state["steps"]["length"]
            print(namespace, state["status"], "attempts", step["attempt"], "result", step["result"])


if __name__ == "__main__":
    main()
