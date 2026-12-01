#!/usr/bin/env python3
"""Release gate for CI. Standard library only, so it runs as a plain script anywhere Python 3.10+ exists.

    gate.py register-version --api URL --agent NAME --revision REV [--commit-sha SHA] [--config-digest D] [--artifact-digest D]
    gate.py check --api URL --suite NAME --agent NAME --candidate REV [--baseline REV] [--report report.json]

The API key is read from the environment variable named by --key-env (default AGENTFABRIC_API_KEY); it is never
accepted on the command line, so it cannot leak into process listings or CI logs.

Exit codes:  0 pass   1 fail   2 blocked   3 insufficient_evidence   4 gate error (bad input, unreachable API, auth)
A non-zero exit fails the CI job. ``blocked`` and ``insufficient_evidence`` fail it too: absence of evidence is not a pass.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
import uuid

EXIT = {"pass": 0, "fail": 1, "blocked": 2, "insufficient_evidence": 3}
ERROR = 4


class GateError(Exception):
    pass


def http_transport(base, key):
    def call(method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"}
        if method == "POST":
            headers["Idempotency-Key"] = uuid.uuid4().hex
        req = urllib.request.Request(base.rstrip("/") + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as response:
                return response.status, json.loads(response.read() or b"null")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read() or b"null")
            except ValueError:
                return exc.code, None
        except (urllib.error.URLError, OSError) as exc:
            raise GateError(f"cannot reach the AgentFabric API at {base}: {exc}") from None
    return call


def _ok(status, body, what):
    if status not in (200, 201):
        message = ((body or {}).get("error") or {}).get("message") if isinstance(body, dict) else None
        raise GateError(f"{what} failed ({status}): {message or 'unexpected response'}")
    return body


def find_version(call, agent, revision):
    items = _ok(*call("GET", "/v1/agent-versions"), "listing agent versions")["items"]
    return next((v for v in items if v["agent"] == agent and v["revision"] == revision), None)


def find_suite(call, name):
    items = _ok(*call("GET", "/v1/suites"), "listing suites")["items"]
    matching = [s for s in items if s["name"] == name]
    return max(matching, key=lambda s: s["version"]) if matching else None


def run(argv, transport=None, out=sys.stdout):
    parser = argparse.ArgumentParser(prog="gate.py")
    parser.add_argument("--api")
    parser.add_argument("--key-env", default="AGENTFABRIC_API_KEY")
    sub = parser.add_subparsers(dest="command", required=True)
    reg = sub.add_parser("register-version")
    reg.add_argument("--agent", required=True)
    reg.add_argument("--revision", required=True)
    for name in ("commit-sha", "config-digest", "artifact-digest", "label"):
        reg.add_argument("--" + name)
    chk = sub.add_parser("check")
    chk.add_argument("--suite", required=True)
    chk.add_argument("--agent", required=True)
    chk.add_argument("--candidate", required=True)
    chk.add_argument("--baseline")
    chk.add_argument("--report")
    args = parser.parse_args(argv)
    try:
        if transport is None:
            key = os.environ.get(args.key_env, "")
            if not args.api or not key:
                raise GateError(f"--api and the {args.key_env} environment variable are required")
            transport = http_transport(args.api, key)
        if args.command == "register-version":
            body = {k: v for k, v in {"agent": args.agent, "revision": args.revision, "commit_sha": args.commit_sha,
                                      "config_digest": args.config_digest, "artifact_digest": args.artifact_digest,
                                      "label": args.label}.items() if v}
            version = _ok(*transport("POST", "/v1/agent-versions", body), "registering the version")
            print(f"registered {version['agent']}@{version['revision']} as {version['id']}", file=out)
            return 0
        suite = find_suite(transport, args.suite)
        if suite is None:
            raise GateError(f"suite {args.suite!r} is not registered")
        candidate = find_version(transport, args.agent, args.candidate)
        baseline = find_version(transport, args.agent, args.baseline) if args.baseline else None
        if candidate is None or (args.baseline and baseline is None):
            missing = args.candidate if candidate is None else args.baseline
            report = {"schema": "agentfabric.release_report/1", "outcome": "blocked", "exit_code": EXIT["blocked"],
                      "findings": [f"revision {missing!r} of {args.agent!r} is not registered; register it before gating"]}
            return _finish(report, args.report, out)
        check = _ok(*transport("POST", "/v1/release-checks", {
            "suite_id": suite["id"], "candidate_version_id": candidate["id"],
            **({"baseline_version_id": baseline["id"]} if baseline else {})}), "running the release check")
        report = check["report"]
        report["stale"], report["report_intact"] = check["stale"], check["report_intact"]
        return _finish(report, args.report, out)
    except GateError as exc:
        print(f"gate error: {exc}", file=sys.stderr)
        return ERROR


def _finish(report, path, out):
    if path:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, sort_keys=True)
            handle.write("\n")
    print(f"AgentFabric release gate: {report['outcome'].upper()}", file=out)
    for finding in report.get("findings", []):
        print(f"  - {finding}", file=out)
    for note in report.get("notes", []):
        print(f"  note: {note}", file=out)
    return EXIT[report["outcome"]]


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
