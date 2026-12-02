"""``python -m agentfabric.studio {serve,worker,bootstrap,issue-key,migrate-to-postgres,doctor,openapi}``."""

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
        settings = Settings(**{**settings.__dict__, "data_dir": Path(args.data_dir).expanduser().resolve(),
                               "data_dir_explicit": True})
    return settings


def cmd_serve(args):
    import uvicorn
    from .api import create_app
    settings = _settings(args)
    uvicorn.run(create_app(settings), host=args.host, port=args.port, log_level="warning", access_log=False)
    return 0


def cmd_worker(args):
    from .worker import main as worker_main
    return worker_main(["--data-dir", str(Path(args.data_dir).resolve())] if args.data_dir else [])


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


def cmd_issue_key(args):
    """Issue an extra operator key carrying restricted permissions. Granting them is an out-of-band, host-level act:
    there is deliberately no HTTP endpoint for it, so a compromised API key cannot mint a reconciler or approver."""
    settings = _settings(args)
    conn = open_db(settings)
    try:
        ws = conn.execute("SELECT id FROM workspaces WHERE name=?", (args.workspace,)).fetchone()
        if ws is None:
            print("unknown workspace", file=sys.stderr)
            return 2
        try:
            key_id, token = create_key(conn, ws["id"], "operator", args.label, permissions=args.permission)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    finally:
        conn.close()
    out = Path(args.env_file)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(f"AGENTFABRIC_KEY={token}\n")
    print(json.dumps({"key_id": key_id, "permissions": sorted(set(args.permission)), "env_file": str(out)}))
    return 0


def cmd_migrate_to_postgres(args):
    """Copy this data directory's SQLite control plane into an EMPTY PostgreSQL database (URL from the environment)."""
    from .migrate_data import MigrationError, copy_sqlite_to_postgres
    url = os.environ.get("AGENTFABRIC_DATABASE_URL", "").strip()
    source = (Path(args.data_dir).expanduser().resolve() if args.data_dir else load_settings().data_dir) / "studio.db"
    if not url:
        print("set AGENTFABRIC_DATABASE_URL to the target postgresql:// URL", file=sys.stderr)
        return 2
    if not source.exists():
        print(f"no SQLite control plane at {source}", file=sys.stderr)
        return 2
    try:
        report = copy_sqlite_to_postgres(source, url)
    except MigrationError as exc:
        print(f"migration refused or failed (target left unchanged): {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"migrated_rows": report["rows"], "tables": {t: v["rows"] for t, v in report["tables"].items()},
                      "note": "execution journals and run directories are not copied; move AGENTFABRIC_DATA_DIR separately"}))
    return 0


def cmd_backup(args):
    import shutil
    import tempfile
    from .backup import BackupError, create_backup, encrypt_backup
    from .db import connect
    settings = _settings(args)
    conn = connect(settings.control_db, settings=settings)
    try:
        if args.encrypt:  # the plaintext directory exists only briefly, 0700, beside the data directory, and is always removed
            scratch = tempfile.mkdtemp(dir=settings.data_dir, prefix=".backup-")
            try:
                report = create_backup(conn, settings, Path(scratch) / "backup")
                encrypt_backup(Path(scratch) / "backup", args.to, os.environ.get("AGENTFABRIC_BACKUP_KEYS", ""))
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
            report["encrypted"] = True
        else:
            report = create_backup(conn, settings, args.to)
        print(json.dumps(report))
    except BackupError as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


def cmd_verify_backup(args):
    import shutil
    import tempfile
    from .backup import BackupError, decrypt_backup, verify_backup
    try:
        if Path(args.path).is_file():
            scratch = tempfile.mkdtemp(prefix=".verify-")
            try:
                problems = verify_backup(decrypt_backup(args.path, Path(scratch) / "plain", os.environ.get("AGENTFABRIC_BACKUP_KEYS", "")))
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
        else:
            problems = verify_backup(args.path)
    except BackupError as exc:
        problems = [str(exc)]
    print(json.dumps({"ok": not problems, "problems": problems}))
    return 1 if problems else 0


def cmd_restore(args):
    import shutil
    import tempfile
    from .backup import BackupError, decrypt_backup, restore_backup
    settings = _settings(args)
    try:
        if Path(args.path).is_file():
            scratch = tempfile.mkdtemp(dir=settings.data_dir, prefix=".restore-")
            try:
                source = decrypt_backup(args.path, Path(scratch) / "plain", os.environ.get("AGENTFABRIC_BACKUP_KEYS", ""))
                print(json.dumps(restore_backup(source, settings)))
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
        else:
            print(json.dumps(restore_backup(args.path, settings)))
    except BackupError as exc:
        print(f"restore refused or failed (target left unchanged): {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_seal_runs(args):
    """Publish sealed bundles for completed runs that predate them (needed before moving to shared storage)."""
    from .backup import seal_legacy_runs
    settings = _settings(args)
    conn = open_db(settings)
    try:
        print(json.dumps(seal_legacy_runs(conn, settings)))
    finally:
        conn.close()
    return 0


def cmd_rotate_secret_keys(args):
    """Re-encrypt every stored secret with the ACTIVE (first) master key. Add the new key first, run this, then drop the old."""
    from .vault import VaultError, open_vault, rotate_all
    settings = _settings(args)
    try:
        vault = open_vault(settings)
    except VaultError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if vault is None:
        print("set AGENTFABRIC_SECRET_KEYS first", file=sys.stderr)
        return 2
    conn = open_db(settings)
    try:
        result = rotate_all(conn, vault)
    finally:
        conn.close()
    print(json.dumps({"active_key": vault.active, **result}))
    return 1 if result["unreadable"] else 0


def cmd_generate_secret_key(args):
    from .vault import generate_key
    print(generate_key())
    return 0


def cmd_doctor(args):
    """First-run diagnostics: everything a new install needs, with an actionable message per failure."""
    import shutil
    from . import connections as conns
    from .config import production_problems

    settings = _settings(args)
    results = []

    def add(check_id, state, detail):
        results.append({"id": check_id, "state": state, "detail": detail})

    add("python", "pass" if sys.version_info >= (3, 11) else "fail",
        f"Python {sys.version_info.major}.{sys.version_info.minor}" + ("" if sys.version_info >= (3, 11)
                                                                        else " (3.11 or newer required)"))
    add("environment", "pass", settings.environment)
    for problem in production_problems(settings):
        add("production_config", "fail", problem)
    try:
        conn = open_db(settings)
        add("data_dir", "pass", f"{settings.data_dir} writable, control plane migrated")
    except Exception as exc:
        add("data_dir", "fail", f"cannot prepare {settings.data_dir}: {type(exc).__name__}")
        conn = None
    free_mb = shutil.disk_usage(settings.data_dir if settings.data_dir.exists() else settings.data_dir.parent).free // 2**20
    add("disk", "pass" if free_mb >= 200 else "fail", f"{free_mb} MiB free (200 MiB minimum)")
    if conn is not None:
        _, verification = conns.verify_native(conn, settings)
        for check in verification["checks"]:
            state = check["state"]
            if check["id"] == "worker" and state == "fail":
                state, check["detail"] = "warn", "no worker running yet: start one with `python -m agentfabric.studio worker`"
            add(check["id"], state, check["detail"])
        conn.close()
    if args.json:
        print(json.dumps({"ok": not any(r["state"] == "fail" for r in results), "checks": results}, indent=2))
    else:
        marks = {"pass": "ok  ", "warn": "warn", "fail": "FAIL"}
        for r in results:
            print(f"[{marks[r['state']]}] {r['id']:<18} {r['detail']}")
    return 1 if any(r["state"] == "fail" for r in results) else 0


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
    issue = sub.add_parser("issue-key")
    issue.add_argument("--workspace", default="demo")
    issue.add_argument("--label", required=True)
    issue.add_argument("--permission", action="append", default=[], choices=["reconcile", "approve", "secrets", "accept_risk"])
    issue.add_argument("--env-file", required=True)
    issue.add_argument("--data-dir")
    mig = sub.add_parser("migrate-to-postgres")
    mig.add_argument("--data-dir")
    bk = sub.add_parser("backup")
    bk.add_argument("--to", required=True)
    bk.add_argument("--encrypt", action="store_true", help="write ONE encrypted file (key: AGENTFABRIC_BACKUP_KEYS)")
    bk.add_argument("--data-dir")
    vb = sub.add_parser("verify-backup")
    vb.add_argument("path")
    rs = sub.add_parser("restore")
    rs.add_argument("path")
    rs.add_argument("--data-dir")
    sr = sub.add_parser("seal-runs")
    sr.add_argument("--data-dir")
    rk = sub.add_parser("rotate-secret-keys")
    rk.add_argument("--data-dir")
    sub.add_parser("generate-secret-key")
    doctor = sub.add_parser("doctor")
    doctor.add_argument("--data-dir")
    doctor.add_argument("--json", action="store_true")
    spec = sub.add_parser("openapi")
    spec.add_argument("--output")
    args = parser.parse_args(argv)
    return {"serve": cmd_serve, "worker": cmd_worker, "bootstrap": cmd_bootstrap, "issue-key": cmd_issue_key, "doctor": cmd_doctor,
            "migrate-to-postgres": cmd_migrate_to_postgres,
            "backup": cmd_backup, "verify-backup": cmd_verify_backup, "restore": cmd_restore, "seal-runs": cmd_seal_runs,
            "rotate-secret-keys": cmd_rotate_secret_keys, "generate-secret-key": cmd_generate_secret_key, "openapi": cmd_openapi}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
