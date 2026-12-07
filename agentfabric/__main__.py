"""Offline inspection of existing AgentFabric databases.

No command loads workflow definitions, imports adapters, or dispatches tools.
Checkpoint creation is the only command that writes application records.
"""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

from . import AgentFabricError, IntegrityError, Runtime, __version__
from .storage import APPLICATION_ID, SCHEMA_VERSION


class DatabaseNotFound(AgentFabricError):
    """The requested existing database was not found."""


def _existing_database(value):
    path = Path(value).expanduser()
    try:
        with path.open("rb") as stream:
            header = stream.read(100)
    except FileNotFoundError:
        raise DatabaseNotFound("An existing AgentFabric database is required") from None
    # SQLite's fixed database header stores user_version at 60 and application_id
    # at 68, as big-endian 32-bit fields. Reading the header cannot initialize an
    # empty database and leaves hot-journal recovery to Store under ownership.
    # Store still checks the schema and complete history after taking its lock.
    if (len(header) != 100 or header[:16] != b"SQLite format 3\x00"
            or int.from_bytes(header[60:64], "big") != SCHEMA_VERSION
            or int.from_bytes(header[68:72], "big") != APPLICATION_ID):
        raise IntegrityError("An initialized AgentFabric database is required")
    return path


def _parser():
    parser = argparse.ArgumentParser(
        prog="python -m agentfabric",
        description="Inspect local workflow history without executing adapters.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("inspect", "validate and print a run's durable state"),
        ("replay", "reconstruct state without dispatching tools"),
        ("events", "validate and print the ordered event history"),
        ("checkpoint", "create a validated historical checkpoint"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--db", required=True, help="existing local database path")
        command.add_argument("--namespace", required=True)
        command.add_argument("--run-id", required=True)
        if name == "replay":
            command.add_argument("--full", action="store_true", help="ignore checkpoints")
        if name == "checkpoint":
            command.add_argument("--at-seq", type=int, help="historical event sequence; defaults to the head")
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        path = _existing_database(args.db)
        with Runtime(path, existing_only=True) as runtime:
            if args.command == "events":
                result = runtime.events(args.namespace, args.run_id)
            elif args.command == "checkpoint":
                result = runtime.checkpoint(args.namespace, args.run_id, at_seq=args.at_seq)
            elif args.command == "replay":
                result = {
                    "mode": "full" if args.full else "checkpoint_validated",
                    "state": runtime.replay(args.namespace, args.run_id, use_checkpoint=not args.full),
                }
            else:
                result = runtime.replay(args.namespace, args.run_id)
        print(json.dumps(result, sort_keys=True, allow_nan=False))
        return 0
    except (AgentFabricError, OSError, sqlite3.Error, ValueError) as exc:
        # Unexpected OS/SQLite details can contain paths or database contents.
        message = str(exc) if isinstance(exc, AgentFabricError) else "Database command failed"
        print(json.dumps({"error": {"type": type(exc).__name__, "message": message}}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
