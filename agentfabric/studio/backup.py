"""Consistent backup and verified restore of the whole control plane: database rows AND sealed run bundles.

Format (a directory, engine-independent, so SQLite -> PostgreSQL restores work):
    manifest.json            written LAST; its presence marks a complete backup
    tables/<table>.ndjson    one JSON array per row, columns as listed in the manifest
    artifacts/<ws>/<sha256>  every sealed run bundle referenced by the snapshot

Consistency argument: rows are read inside ONE snapshot transaction (SQLite read transaction / PostgreSQL REPEATABLE READ),
and bundles are immutable and never deleted while referenced, so every bundle a snapshot row points at can be copied
afterwards. A bundle published after the snapshot is simply not part of it.

Integrity: every table file and artifact is hashed in the manifest; rows additionally carry the order-independent digest
used by the SQLite->PostgreSQL migration tool, so a restore proves the target holds the same data, not just the same counts.

The backup contains customer evidence and key HASHES (never plaintext keys). Treat it as sensitive: it is created
0700 and this tool does not encrypt it; encrypt it in the storage you copy it to.
"""
import hashlib
import json
import os
import shutil
import time
from contextlib import closing
from pathlib import Path

from .artifacts import ArtifactMissing, open_store, sha256_file
from .db import MIGRATIONS, connect, is_postgres, migrate, schema_version
from .migrate_data import MigrationError, _digest

SCHEMA = "agentfabric.backup/1"


class BackupError(Exception):
    pass


# ------------------------------------------------------------------------------------------------ schema introspection
def table_names(conn):
    if is_postgres(conn):
        rows = conn.execute("SELECT relname FROM pg_class WHERE relkind='r' AND relnamespace=current_schema()::regnamespace").fetchall()
    else:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
    return sorted(r[0] for r in rows if r[0] != "schema_version")


def columns(conn, table):
    if is_postgres(conn):
        rows = conn.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() "
                            "AND table_name=? ORDER BY ordinal_position", (table,)).fetchall()
    else:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return [r[1] for r in rows]
    return [r[0] for r in rows]


def table_order(conn, tables):
    """Parents before children, from the declared foreign keys of THIS database."""
    if is_postgres(conn):
        pairs = conn.execute("SELECT a.relname, b.relname FROM pg_constraint c JOIN pg_class a ON a.oid=c.conrelid "
                             "JOIN pg_class b ON b.oid=c.confrelid WHERE c.contype='f' "
                             "AND a.relnamespace=current_schema()::regnamespace").fetchall()
        deps = {t: set() for t in tables}
        for child, parent in pairs:
            if child in deps and parent != child:
                deps[child].add(parent)
    else:
        deps = {t: {r[2] for r in conn.execute(f"PRAGMA foreign_key_list({t})") if r[2] != t} for t in tables}
    ordered, remaining = [], set(tables)
    while remaining:
        ready = sorted(t for t in remaining if not (deps[t] & remaining))
        if not ready:
            raise BackupError("cyclic foreign keys")
        ordered.extend(ready)
        remaining -= set(ready)
    return ordered


def _write_json(path, obj):
    path.write_text(json.dumps(obj, sort_keys=True, indent=1))


# ------------------------------------------------------------------------------------------------ create
def create_backup(conn, settings, dest):
    started = time.monotonic()
    dest = Path(dest)
    if dest.exists() and any(dest.iterdir()):
        raise BackupError("the backup directory must be empty or new")
    (dest / "tables").mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(dest, 0o700)
    tables = table_names(conn)
    manifest = {"schema": SCHEMA, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "schema_version": schema_version(conn), "engine": "postgres" if is_postgres(conn) else "sqlite",
                "tables": {}, "artifacts": []}
    conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY" if is_postgres(conn) else "BEGIN")
    try:
        refs = set()
        for table in tables:
            cols = columns(conn, table)
            file = dest / "tables" / f"{table}.ndjson"
            digest_rows, count = [], 0
            total = 0
            with open(file, "w") as out:
                cursor = conn.execute(f"SELECT {','.join(cols)} FROM {table}")
                for row in cursor:
                    values = list(row)
                    out.write(json.dumps(values, default=str) + "\n")
                    digest_rows.append(tuple(values))
                    count += 1
                total = count
            if table == "runs":
                idx = cols.index("bundle_sha256"), cols.index("workspace_id"), cols.index("bundle_size")
                refs.update((r[idx[1]], r[idx[0]], r[idx[2]]) for r in digest_rows if r[idx[0]])
            if table == "registered_artifacts":
                idx = cols.index("sha256"), cols.index("workspace_id"), cols.index("size")
                refs.update((r[idx[1]], r[idx[0]], r[idx[2]]) for r in digest_rows if r[idx[0]])
            manifest["tables"][table] = {"columns": cols, "rows": total, "digest": _digest(digest_rows),
                                         "file_sha256": sha256_file(file)}
    finally:
        conn.execute("ROLLBACK")
    store = open_store(settings)
    for workspace, sha, size in sorted(refs):
        target = dest / "artifacts" / workspace / sha
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            store.get_to(workspace, sha, target)  # re-hashes: a corrupt object fails the backup, it is not copied silently
        except ArtifactMissing as exc:
            raise BackupError(f"a run references a bundle that is not in the store ({workspace}/{sha[:12]})") from exc
        manifest["artifacts"].append({"workspace": workspace, "sha256": sha, "size": os.path.getsize(target)})
    _write_json(dest / "manifest.json", manifest)  # last: marks the backup complete
    return {"tables": len(tables), "rows": sum(t["rows"] for t in manifest["tables"].values()),
            "artifacts": len(refs), "bytes": sum(a["size"] for a in manifest["artifacts"]),
            "seconds": round(time.monotonic() - started, 3), "schema_version": manifest["schema_version"]}


# ------------------------------------------------------------------------------------------------ verify
def _load_manifest(src):
    path = Path(src) / "manifest.json"
    if not path.exists():
        raise BackupError("incomplete backup: manifest.json is missing")
    manifest = json.loads(path.read_text())
    if manifest.get("schema") != SCHEMA:
        raise BackupError("unknown backup format")
    return manifest


def _rows(file):
    with open(file) as handle:
        for line in handle:
            yield tuple(json.loads(line))


def verify_backup(src):
    """Re-derive every hash and digest from the files. Returns the problems found (empty = intact)."""
    src = Path(src)
    problems = []
    manifest = _load_manifest(src)
    for table, meta in manifest["tables"].items():
        file = src / "tables" / f"{table}.ndjson"
        if not file.exists():
            problems.append(f"table file missing: {table}")
            continue
        if sha256_file(file) != meta["file_sha256"]:
            problems.append(f"table file altered: {table}")
            continue
        rows = list(_rows(file))
        if len(rows) != meta["rows"] or _digest(rows) != meta["digest"]:
            problems.append(f"table content does not match its digest: {table}")
    covered = {(a["workspace"], a["sha256"]) for a in manifest["artifacts"]}
    # Earlier snapshots could include registry rows but omit their immutable bytes.
    # Table hashes alone cannot establish a complete, usable restore.
    for table, sha_column in (("runs", "bundle_sha256"), ("registered_artifacts", "sha256")):
        meta = manifest["tables"].get(table)
        file = src / "tables" / f"{table}.ndjson"
        if not meta or not file.exists() or sha256_file(file) != meta["file_sha256"]:
            continue
        cols = meta["columns"]
        for row in _rows(file):
            sha, workspace = row[cols.index(sha_column)], row[cols.index("workspace_id")]
            if sha and (workspace, sha) not in covered:
                problems.append(f"backup omits referenced artifact: {workspace}/{sha[:12]}")
    for art in manifest["artifacts"]:
        path = src / "artifacts" / art["workspace"] / art["sha256"]
        if not path.exists():
            problems.append(f"artifact missing: {art['sha256'][:12]}")
        elif sha256_file(path) != art["sha256"]:
            problems.append(f"artifact corrupt: {art['sha256'][:12]}")
    return problems


# ------------------------------------------------------------------------------------------------ restore
def restore_backup(src, settings):
    """Restore into an EMPTY control plane (any engine) and an artifact store. Verifies before and after."""
    started = time.monotonic()
    src = Path(src)
    problems = verify_backup(src)
    if problems:
        raise BackupError("the backup failed verification, nothing was restored: " + "; ".join(problems[:5]))
    manifest = _load_manifest(src)
    if manifest["schema_version"] > len(MIGRATIONS):
        raise BackupError("the backup is from a newer build")
    store = open_store(settings)
    settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(connect(settings.control_db, settings=settings)) as conn:
        migrate(conn)
        if manifest["schema_version"] != schema_version(conn):
            raise BackupError("the backup schema version differs from this build; restore with a matching build, then upgrade")
        for table in table_names(conn):
            if conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
                raise BackupError(f"the target is not empty (table {table} has rows)")
        # 1) bundles first: idempotent and harmless if we crash before the database commit (they are just orphans)
        for art in manifest["artifacts"]:
            store.put(art["workspace"], src / "artifacts" / art["workspace"] / art["sha256"], art["sha256"])
        # 2) the database, atomically
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table in table_order(conn, list(manifest["tables"])):
                meta = manifest["tables"][table]
                cols = meta["columns"]
                marks = ",".join("?" for _ in cols)
                for values in _rows(src / "tables" / f"{table}.ndjson"):
                    conn.execute(f"INSERT INTO {table}({','.join(cols)}) VALUES ({marks})", values)
                got = [tuple(r) for r in conn.execute(f"SELECT {','.join(cols)} FROM {table}")]
                if len(got) != meta["rows"] or _digest(got) != meta["digest"]:
                    raise BackupError(f"restored table {table} does not match the backup")
            if is_postgres(conn) and manifest["tables"].get("audit_log", {}).get("rows"):
                conn.execute("SELECT setval(pg_get_serial_sequence('audit_log','id'), (SELECT MAX(id) FROM audit_log))")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        missing = [a["sha256"][:12] for a in manifest["artifacts"] if not store.exists(a["workspace"], a["sha256"])]
        if missing:
            raise BackupError("restored database references bundles that are not in the store: " + ", ".join(missing[:5]))
    return {"rows": sum(t["rows"] for t in manifest["tables"].values()), "artifacts": len(manifest["artifacts"]),
            "seconds": round(time.monotonic() - started, 3), "schema_version": manifest["schema_version"]}


# ------------------------------------------------------------------------------------------------ legacy runs
def seal_legacy_runs(conn, settings):
    """Publish bundles for completed runs that predate them, from their local working copy. Returns counts."""
    files = conn.files
    done = skipped = 0
    rows = conn.execute("SELECT * FROM runs WHERE completed_at IS NOT NULL AND bundle_sha256 IS NULL").fetchall()
    for row in rows:
        local = files.work_dir(row["workspace_id"], row["id"])
        if not local.exists():
            local = Path(row["run_dir"]) if row["run_dir"] and Path(row["run_dir"]).exists() else None
        if local is None:
            skipped += 1
            continue
        sha, size, manifest = files.seal(row["workspace_id"], local)
        conn.execute("UPDATE runs SET bundle_sha256=?, bundle_size=?, bundle_manifest_json=? WHERE id=? AND bundle_sha256 IS NULL",
                     (sha, size, json.dumps(manifest, sort_keys=True), row["id"]))
        done += 1
    return {"sealed": done, "skipped_no_files": skipped}


# ------------------------------------------------------------------------------------------------ encrypted backups
ENC_MAGIC = b"AFBK1\n"
ENC_CHUNK = 1024 * 1024


def _backup_keys(spec):
    from .vault import VaultError, parse_keys
    keys = parse_keys(spec)
    if not keys:
        raise BackupError("set AGENTFABRIC_BACKUP_KEYS to '<id>:<base64 of 32 bytes>' (python -m agentfabric.studio generate-secret-key)")
    return keys


def encrypt_backup(src_dir, dest_file, keys_spec):
    """Seal a backup directory into ONE authenticated-encrypted file (AES-256-GCM, 1 MiB chunks).

    Each chunk's nonce is unique and its associated data binds the file header, the chunk index and a final-chunk flag, so a
    modified, reordered, duplicated or TRUNCATED file fails authentication instead of decrypting to something shorter.
    The key never touches the file; only its id does, so keys can rotate (new backups use the first key, old ones stay readable)."""
    import hashlib
    import tarfile
    import tempfile
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key_id, key = _backup_keys(keys_spec)[0]
    salt = os.urandom(16)
    header = ENC_MAGIC + json.dumps({"key_id": key_id, "salt": salt.hex(), "chunk": ENC_CHUNK}, sort_keys=True).encode() + b"\n"
    aead = AESGCM(hashlib.sha256(b"agentfabric.backup/1|" + key + salt).digest())
    with tempfile.TemporaryFile() as plain:
        with tarfile.open(fileobj=plain, mode="w") as tar:
            tar.add(src_dir, arcname="backup")
        plain.seek(0)
        fd = os.open(dest_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(header)
            index, chunk = 0, plain.read(ENC_CHUNK)
            while True:
                following = plain.read(ENC_CHUNK)
                final = not following
                nonce = os.urandom(12)
                out.write(len(chunk).to_bytes(4, "big") + nonce + aead.encrypt(nonce, chunk, header + index.to_bytes(8, "big") + (b"F" if final else b"M")))
                if final:
                    break
                index, chunk = index + 1, following
            out.flush()
            os.fsync(out.fileno())


def decrypt_backup(src_file, dest_dir, keys_spec):
    """Decrypt into ``dest_dir`` (must not exist). Any failure leaves nothing behind and raises BackupError."""
    import hashlib
    import tarfile
    import tempfile
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    keys = dict(_backup_keys(keys_spec))
    with open(src_file, "rb") as handle:
        if handle.readline() != ENC_MAGIC:
            raise BackupError("not an encrypted AgentFabric backup")
        meta_line = handle.readline()
        header = ENC_MAGIC + meta_line
        try:
            meta = json.loads(meta_line)
            key = keys[meta["key_id"]]
        except (ValueError, KeyError):
            raise BackupError("the key that encrypted this backup is not configured") from None
        aead = AESGCM(hashlib.sha256(b"agentfabric.backup/1|" + key + bytes.fromhex(meta["salt"])).digest())
        with tempfile.TemporaryFile() as plain:
            index = 0
            while True:
                prefix = handle.read(4)
                if len(prefix) < 4:
                    raise BackupError("the encrypted backup is truncated")
                size = int.from_bytes(prefix, "big")
                nonce, blob = handle.read(12), handle.read(size + 16)
                if len(nonce) < 12 or len(blob) < size + 16:
                    raise BackupError("the encrypted backup is truncated")
                at_end = handle.read(1) == b""
                if not at_end:
                    handle.seek(-1, 1)
                try:
                    plain.write(aead.decrypt(nonce, blob, header + index.to_bytes(8, "big") + (b"F" if at_end else b"M")))
                except InvalidTag:
                    raise BackupError("the encrypted backup failed authentication (altered, truncated or wrong key)") from None
                if at_end:
                    break
                index += 1
            plain.seek(0)
            dest = Path(dest_dir)
            dest.mkdir(parents=True, mode=0o700)
            with tarfile.open(fileobj=plain, mode="r") as tar:
                for member in tar.getmembers():
                    if not (member.isfile() or member.isdir()) or member.name.startswith("/") or ".." in Path(member.name).parts:
                        raise BackupError("unsafe entry in backup archive")
                tar.extractall(dest, filter="data")
    return dest / "backup"
