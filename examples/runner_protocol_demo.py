"""Executable example of the external-runner protocol (what a runner such as the Go Runner must do), in ~100 lines of stdlib.

The Python worker that OWNS the claim derives the execution token and hands it to the runner; here one process plays both.

    python -m examples.runner_protocol_demo --url http://127.0.0.1:8787 --operator-key afk_... --execution-secret <>=32 chars> \
        --workspace ws_... --job job_... --worker worker-1 --epoch 1 --authorization act_... --ledger /path/provider.db

Prints one JSON object summarising each protocol step. Exit code 0 only if every step behaved as the contract says.
"""
import argparse
import hashlib
import json
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from agentfabric.studio import artifacts, executions
from agentfabric.studio.providers import EffectLedger


def main(argv=None):
    p = argparse.ArgumentParser()
    for name in ("url", "operator-key", "execution-secret", "workspace", "job", "worker", "authorization", "ledger"):
        p.add_argument(f"--{name}", required=True)
    p.add_argument("--epoch", type=int, required=True)
    p.add_argument("--incarnation", default="demo-runner-1")
    args = p.parse_args(argv)
    token = executions.token_for(args.execution_secret, args.workspace, args.job, args.worker, args.epoch)

    def call(method, path, body=None, data=None, content_type="application/json"):
        raw = data if data is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(args.url + path, data=raw, method=method, headers={
            "Authorization": f"Bearer {args.operator_key}", "X-Execution-Token": token, "Content-Type": content_type,
            "Idempotency-Key": uuid.uuid4().hex})
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                return response.status, json.loads(response.read() or b"null")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"null")

    claim = {"job_id": args.job, "worker_id": args.worker, "lease_epoch": args.epoch}
    steps = {}
    # 1. admit: pin this incarnation (and an immutable deadline) for the claim
    code, admission = call("POST", "/v1/executions/admit", {**claim, "incarnation": args.incarnation, "deadline_seconds": 600})
    steps["admit"] = code
    # 2. state: stop whenever proceed is false
    code, state = call("GET", f"/v1/executions/{args.job}/state?worker_id={args.worker}&lease_epoch={args.epoch}")
    steps["state"] = [code, state["proceed"]]
    # 3. dispatch: durable intent BEFORE the provider call
    op = {**claim, "incarnation": args.incarnation, "op_id": f"demo-op-{args.job[-8:]}", "tool": "issue_refund", "provider": "bank",
          "environment": "staging", "args": {"order_id": "A-100", "amount": 1200}, "authorization_id": args.authorization}
    code, began = call("POST", "/v1/dispatch/begin", op)
    steps["begin"] = [code, began["decision"]]
    intent = began["intent"]
    # 4. the provider call, with the stable idempotency key from the intent
    receipt = EffectLedger(args.ledger, name="bank").apply("refund", "A-100", 1200, effect_key=intent["idempotency_key"])
    # 5. complete THIS attempt
    code, done = call("POST", f"/v1/dispatch/{intent['id']}/complete", {**claim, "incarnation": args.incarnation,
                                                                         "attempt_id": intent["attempt_id"], "outcome": "succeeded", "receipt": receipt})
    steps["complete"] = [code, done["status"]]
    # 6. facts: immutable observations
    code, facts = call("POST", "/v1/executions/facts", {**claim, "incarnation": args.incarnation, "kind": "exit", "facts": {"exit_code": 0}})
    steps["facts"] = code
    # 7. artifact: announce -> upload -> verified registration
    with tempfile.TemporaryDirectory() as tmp:
        run = Path(tmp) / "run"
        run.mkdir()
        (run / "output.json").write_text(json.dumps({"refund": receipt}))
        scratch = Path(tmp) / "s"
        scratch.mkdir()
        bundle, sha, size, manifest = artifacts.pack(run, scratch)
        content = Path(bundle).read_bytes()
    code, intent_a = call("POST", "/v1/artifacts/intents", {**claim, "incarnation": args.incarnation, "kind": "run_bundle", "sha256": sha,
                                                              "size": size, "manifest": {"files": manifest["files"]}})
    steps["artifact_intent"] = code
    q = f"job_id={args.job}&worker_id={args.worker}&lease_epoch={args.epoch}&incarnation={args.incarnation}"
    code, _ = call("PUT", f"/v1/artifacts/intents/{intent_a['id']}/content?{q}", data=content, content_type="application/octet-stream")
    steps["artifact_upload"] = code
    code, registered = call("POST", f"/v1/artifacts/intents/{intent_a['id']}/register", {**claim, "incarnation": args.incarnation})
    steps["artifact_register"] = [code, registered.get("sha256") == sha]
    print(json.dumps(steps, sort_keys=True))
    ok = (steps["admit"] == 200 and steps["state"] == [200, True] and steps["begin"] == [200, "dispatch"] and steps["complete"] == [200, "succeeded"]
          and steps["facts"] == 201 and steps["artifact_intent"] == 201 and steps["artifact_upload"] == 200 and steps["artifact_register"] == [200, True])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
