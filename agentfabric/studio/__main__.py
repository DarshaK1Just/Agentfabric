"""``python -m agentfabric.studio {serve,worker,bootstrap,openapi}``."""

import argparse
import json
import os
import sys
from pathlib import Path

from .auth import create_key, create_workspace
from .config import Settings, load_settings
from .db import open_db


def _settings(args):
    settings = load_settings()
    if getattr(args, "data_dir", None):
        settings = Settings(**{**settings.__dict__, "data_dir": Path(args.data_dir).expanduser().resolve()})
    return settings


def cmd_serve(args):
    import uvicorn
    from .api import create_app
    settings = _settings(args)
    uvicorn.run(create_app(settings), host=args.host, port=args.port, log_level="warning", access_log=False)
    return 0


def cmd_worker(args):
    from .worker import main as worker_main
    return worker_main(["--data-dir", str(_settings(args).data_dir)])


def cmd_bootstrap(args):
    """Create a workspace and an operator + viewer key. Tokens go to a 0600 file, never to stdout."""
    settings = _settings(args)
    conn = open_db(settings)
    existing = conn.execute("SELECT id FROM workspaces WHERE name=?", (args.workspace,)).fetchone()
    if existing:
        print(json.dumps({"workspace": existing["id"], "created": False}))
        return 0
    ws = create_workspace(conn, args.workspace)
    _, operator = create_key(conn, ws, "operator", "studio-proxy")
    _, viewer = create_key(conn, ws, "viewer", "read-only")
    out = Path(args.env_file)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(f"AGENTFABRIC_OPERATOR_KEY={operator}\nAGENTFABRIC_VIEWER_KEY={viewer}\n")
    print(json.dumps({"workspace": ws, "created": True, "env_file": str(out)}))
    return 0


def cmd_openapi(args):
    from .api import create_app
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(Settings(data_dir=Path(tmp)))
        text = json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"
    if args.output:
        Path(args.output).write_text(text)
    else:
        sys.stdout.write(text)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agentfabric.studio")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8787)
    serve.add_argument("--data-dir")
    worker = sub.add_parser("worker")
    worker.add_argument("--data-dir")
    boot = sub.add_parser("bootstrap")
    boot.add_argument("--workspace", default="demo")
    boot.add_argument("--env-file", required=True)
    boot.add_argument("--data-dir")
    spec = sub.add_parser("openapi")
    spec.add_argument("--output")
    args = parser.parse_args(argv)
    return {"serve": cmd_serve, "worker": cmd_worker, "bootstrap": cmd_bootstrap, "openapi": cmd_openapi}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
