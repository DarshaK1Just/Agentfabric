"""S07 v1 one-request local operator protocol and Python client (POSIX)."""

import argparse
from collections import Counter
import json
import signal
import sqlite3
import subprocess
import sys

from .codec import identifier
from .errors import IntegrityError, RunNotFound, RuntimeBusy, ValidationError
from .storage import Store

LIMIT = 2048
DEADLINE = 3
OPERATIONS = ("health", "inspect", "replay")
ERRORS = {"bad_request", "busy", "missing_database", "missing_run", "invalid_state",
          "unavailable", "timeout"}


class OperatorError(Exception):
    """The message is a stable, payload-free error code."""


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _dispatch(path, raw):
    try:
        if len(raw) > LIMIT:
            raise ValueError
        req = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if (type(req) is not dict or set(req) != {"v", "op", "namespace", "run_id"}
                or type(req["v"]) is not int or req["v"] != 1 or req["op"] not in OPERATIONS):
            raise ValueError
        namespace = identifier(req["namespace"])
        run_id = identifier(req["run_id"])
    except (ValueError, RecursionError, ValidationError):
        raise OperatorError("bad_request") from None

    try:
        with Store(path, read_only=True) as store:
            state = store.replay(namespace, run_id, use_checkpoint=req["op"] != "replay")
        result = {"status": state["status"], "seq": state["seq"]}
        if req["op"] != "health":
            result["step_counts"] = dict(Counter(step["status"] for step in state["steps"].values()))
            result["cancel_requested"] = state["cancel_requested"]
        return result
    except FileNotFoundError:
        raise OperatorError("missing_database") from None
    except RuntimeBusy:
        raise OperatorError("busy") from None
    except RunNotFound:
        raise OperatorError("missing_run") from None
    except (IntegrityError, sqlite3.DatabaseError):
        raise OperatorError("invalid_state") from None


def _timeout(*_):
    raise TimeoutError


def serve(path):
    signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(DEADLINE)
    try:
        raw = sys.stdin.buffer.read(LIMIT + 1)
        reply = {"v": 1, "result": _dispatch(path, raw)}
    except TimeoutError:
        reply = {"v": 1, "error": "timeout"}
    except OperatorError as exc:
        reply = {"v": 1, "error": str(exc)}
    except Exception:
        reply = {"v": 1, "error": "unavailable"}
    finally:
        signal.alarm(0)
    print(json.dumps(reply, sort_keys=True))


class OperatorClient:
    """Launch one private server per call against the configured database."""

    def __init__(self, database):
        self.database = str(database)

    def request(self, operation, namespace, run_id):
        try:
            identifier(namespace)
            identifier(run_id)
            if operation not in OPERATIONS:
                raise ValidationError("operation")
        except ValidationError:
            raise OperatorError("bad_request") from None
        data = json.dumps({"v": 1, "op": operation, "namespace": namespace, "run_id": run_id})
        try:
            worker = subprocess.run(
                [sys.executable, "-m", "agentfabric.operator_api", "serve", "--db", self.database],
                input=data.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=DEADLINE + 1, check=True)
            if len(worker.stdout) > LIMIT:
                raise ValueError
            reply = json.loads(worker.stdout)
            if reply["v"] != 1:
                raise ValueError
            if "error" in reply:
                raise OperatorError(reply["error"] if reply["error"] in ERRORS else "unavailable")
            return reply["result"]
        except subprocess.TimeoutExpired:
            raise OperatorError("timeout") from None
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            raise OperatorError("unavailable") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("serve", *OPERATIONS):
        sub = commands.add_parser(command)
        sub.add_argument("--db", required=True)
        if command != "serve":
            sub.add_argument("namespace")
            sub.add_argument("run_id")
    args = parser.parse_args()
    if args.command == "serve":
        serve(args.db)
    else:
        try:
            print(json.dumps(OperatorClient(args.db).request(args.command, args.namespace, args.run_id)))
        except OperatorError as exc:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
