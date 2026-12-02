"""Portable, immutable, tenant-scoped artifact storage for sealed run bundles.

What lives where
* PostgreSQL / SQLite hold all *mutable transactional state* and the registry of artifacts (``runs.bundle_sha256``).
* A completed run's files (execution journal, provider ledgers, call log, harness log) are sealed into ONE immutable
  *bundle* and published to an artifact store. Object storage is never treated as a database: objects are written once,
  never modified, and addressed by their SHA-256.
* The directory ``AGENTFABRIC_DATA_DIR/runs/<workspace>/<run>`` is a **working copy / cache**. While a run executes it is
  the runtime's scratch space (host-local). After sealing, any host can rebuild it from the store.

Guarantees and their limits
* Identity: ``<workspace>/sha256/<hex>``. Content-addressed, so a duplicate publication is a no-op and a lost response is
  safely retried. Tenants never share a key; a bundle is only fetched for the workspace that owns the run row.
* Atomic visibility: the local store writes a temporary file, fsyncs, then renames; S3 uses a single PUT that carries the
  SHA-256 checksum, which the service verifies. A partial upload is never visible under its final key.
* Crash recovery: an object may be uploaded and its run never finalised (crash between the two). That leaves an *orphan*
  object, harmless and listed by ``orphans()``; nothing is ever half-registered because registration is a database
  transaction fenced by the job lease.
* Integrity: every fetch re-hashes the bytes and every extracted file is checked against the manifest. Missing and
  corrupt objects raise distinct errors; callers report the evidence as unavailable/untrusted, never as passing.
* NOT provided: cross-host *resume* of a run that crashed before sealing. In-flight state stays host-local until sealing;
  a retry on another host re-executes the run from a clean working copy.
"""
import hashlib
import io
import json
import os
import shutil
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

from .util import now_iso

MAX_FILES = 200
MAX_BYTES = 256 * 1024 * 1024
CHUNK = 1024 * 1024
SEAL_MARKER = ".sealed-sha256"
URL_SCHEMES = ("file://", "s3://")


class ArtifactError(Exception):
    pass


class ArtifactMissing(ArtifactError):
    pass


class ArtifactCorrupt(ArtifactError):
    pass


class ArtifactUnsafe(ArtifactError):
    """A bundle tried to escape its directory or exceeded the size limits."""


def _check_workspace(workspace):
    if not workspace or "/" in workspace or ".." in workspace or workspace.startswith("."):
        raise ValueError("invalid workspace id")


def _check_sha(sha):
    if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        raise ValueError("invalid digest")


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ------------------------------------------------------------------------------------------------ bundles
def pack(run_dir, dest_dir):
    """Deterministically archive a run directory. Returns ``(path, sha256, size, manifest)``.

    Deterministic (sorted, zeroed mtime/owner, fixed gzip header) so the same files always yield the same identity."""
    run_dir = Path(run_dir)
    files = sorted(p for p in run_dir.rglob("*") if p.is_file() and p.name != SEAL_MARKER)
    if len(files) > MAX_FILES:
        raise ArtifactUnsafe("too many files to seal")
    manifest = {"schema": "agentfabric.bundle/1",
                "files": [{"path": p.relative_to(run_dir).as_posix(), "size": p.stat().st_size, "sha256": sha256_file(p)}
                          for p in files]}
    if sum(f["size"] for f in manifest["files"]) > MAX_BYTES:
        raise ArtifactUnsafe("run is too large to seal")
    raw = tempfile.NamedTemporaryFile(dir=dest_dir, suffix=".tar", delete=False)
    try:
        with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
            body = json.dumps(manifest, sort_keys=True).encode()
            for name, data in (("MANIFEST.json", body),):
                info = tarfile.TarInfo(name)
                info.size, info.mtime, info.mode = len(data), 0, 0o600
                tar.addfile(info, io.BytesIO(data))
            for entry in manifest["files"]:
                info = tarfile.TarInfo("files/" + entry["path"])
                info.size, info.mtime, info.mode = entry["size"], 0, 0o600
                with open(run_dir / entry["path"], "rb") as handle:
                    tar.addfile(info, handle)
        raw.close()
        return raw.name, sha256_file(raw.name), os.path.getsize(raw.name), manifest
    except BaseException:
        raw.close()
        os.unlink(raw.name)
        raise


def unpack(bundle_path, dest):
    """Safely extract a bundle into the (new, empty) directory ``dest`` and verify every file against its manifest."""
    dest = Path(dest)
    total = 0
    with tarfile.open(bundle_path, "r") as tar:
        members = tar.getmembers()
        if len(members) > MAX_FILES + 1:
            raise ArtifactUnsafe("too many entries")
        manifest = None
        for member in members:
            name = member.name
            if not member.isfile() or name.startswith("/") or ".." in Path(name).parts:
                raise ArtifactUnsafe("unsafe entry in bundle")
            total += member.size
            if total > MAX_BYTES:
                raise ArtifactUnsafe("bundle expands beyond the size limit")
            if name == "MANIFEST.json":
                manifest = json.loads(tar.extractfile(member).read())
                continue
            if not name.startswith("files/"):
                raise ArtifactUnsafe("unexpected entry in bundle")
            target = dest / name[len("files/"):]
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as source, open(target, "wb") as out:
                shutil.copyfileobj(source, out)
        if manifest is None:
            raise ArtifactCorrupt("bundle has no manifest")
    listed = {entry["path"]: entry for entry in manifest["files"]}
    present = {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()}
    if present != set(listed):
        raise ArtifactCorrupt("bundle contents do not match its manifest")
    for path, entry in listed.items():
        if sha256_file(dest / path) != entry["sha256"]:
            raise ArtifactCorrupt(f"file {path} does not match its manifest")
    return manifest


# ------------------------------------------------------------------------------------------------ stores
class LocalStore:
    """Filesystem store: ``<root>/<workspace>/sha256/<hex>``. Atomic via temp file + fsync + rename."""

    kind = "file"

    def __init__(self, root):
        self.root = Path(root)

    def _path(self, workspace, sha):
        _check_workspace(workspace)
        _check_sha(sha)
        return self.root / workspace / "sha256" / sha

    def put(self, workspace, source_path, sha):
        final = self._path(workspace, sha)
        if final.exists():
            return False  # duplicate publication: content-addressed, nothing to do
        final.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = final.parent / f".tmp-{uuid.uuid4().hex}"
        try:
            with open(source_path, "rb") as src, open(tmp, "wb") as out:
                shutil.copyfileobj(src, out)
                out.flush()
                os.fsync(out.fileno())
            if sha256_file(tmp) != sha:
                raise ArtifactCorrupt("bytes changed while publishing")
            os.replace(tmp, final)
            dir_fd = os.open(final.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if tmp.exists():
                tmp.unlink()
        return True

    def get_to(self, workspace, sha, dest_path):
        path = self._path(workspace, sha)
        if not path.exists():
            raise ArtifactMissing(f"{workspace}/{sha[:12]} is not in the store")
        digest = hashlib.sha256()
        with open(path, "rb") as src, open(dest_path, "wb") as out:
            for chunk in iter(lambda: src.read(CHUNK), b""):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != sha:
            raise ArtifactCorrupt(f"{workspace}/{sha[:12]} failed its checksum")

    def exists(self, workspace, sha):
        return self._path(workspace, sha).exists()

    def list(self):
        """Every ``(workspace, sha)`` in the store (for orphan detection and backup)."""
        if not self.root.exists():
            return
        for ws in sorted(p for p in self.root.iterdir() if p.is_dir()):
            for obj in sorted((ws / "sha256").glob("*")) if (ws / "sha256").exists() else []:
                if not obj.name.startswith(".tmp-"):
                    yield ws.name, obj.name

    def delete(self, workspace, sha):
        self._path(workspace, sha).unlink(missing_ok=True)


class S3Store:
    """S3-compatible object store (AWS S3, MinIO, ...). Needs ``boto3`` (``requirements-s3.lock``).

    Credentials come from the standard AWS chain (environment, shared config, role); they are never logged or stored.
    A single PUT carries ``ChecksumSHA256`` so the service rejects bytes that do not match; reads are re-hashed here."""

    kind = "s3"

    def __init__(self, bucket, prefix="", endpoint_url=None, region=None, client=None):
        self.bucket, self.prefix = bucket, prefix.strip("/")
        if client is None:
            try:
                import boto3
                from botocore.config import Config
            except ImportError as exc:
                raise ArtifactError("S3 storage needs boto3 (pip install -r requirements-s3.lock)") from exc
            # A session of its own: boto3's process-wide default session caches the first credentials it resolves, which would
            # silently bind every later store in the process to them.
            client = boto3.session.Session().client("s3", endpoint_url=endpoint_url or None, region_name=region or None,
                                                    config=Config(retries={"max_attempts": 4, "mode": "standard"},
                                                                  connect_timeout=5, read_timeout=30))
        self.client = client

    def _key(self, workspace, sha):
        _check_workspace(workspace)
        _check_sha(sha)
        return "/".join(p for p in (self.prefix, workspace, "sha256", sha) if p)

    def _missing(self, exc):
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        return code in ("404", "NoSuchKey", "NotFound")

    def exists(self, workspace, sha):
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._key(workspace, sha))
            return True
        except Exception as exc:
            if self._missing(exc):
                return False
            raise

    def put(self, workspace, source_path, sha):
        import base64
        if self.exists(workspace, sha):
            return False
        checksum = base64.b64encode(bytes.fromhex(sha)).decode()
        with open(source_path, "rb") as body:
            self.client.put_object(Bucket=self.bucket, Key=self._key(workspace, sha), Body=body,
                                   ChecksumSHA256=checksum, Metadata={"sha256": sha})
        return True

    def get_to(self, workspace, sha, dest_path):
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=self._key(workspace, sha))
        except Exception as exc:
            if self._missing(exc):
                raise ArtifactMissing(f"{workspace}/{sha[:12]} is not in the store") from exc
            raise
        digest = hashlib.sha256()
        with open(dest_path, "wb") as out:
            for chunk in iter(lambda: response["Body"].read(CHUNK), b""):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != sha:
            raise ArtifactCorrupt(f"{workspace}/{sha[:12]} failed its checksum")

    def list(self):
        paginator = self.client.get_paginator("list_objects_v2")
        base = (self.prefix + "/") if self.prefix else ""
        for page in paginator.paginate(Bucket=self.bucket, Prefix=base):
            for item in page.get("Contents", []):
                parts = item["Key"][len(base):].split("/")
                if len(parts) == 3 and parts[1] == "sha256":
                    yield parts[0], parts[2]

    def delete(self, workspace, sha):
        self.client.delete_object(Bucket=self.bucket, Key=self._key(workspace, sha))


def open_store(settings):
    """The configured store: ``AGENTFABRIC_ARTIFACT_STORE`` = ``file:///dir`` | ``s3://bucket/prefix``; default is a
    directory beside the data directory."""
    url = settings.artifact_store
    if not url:
        return LocalStore(settings.data_dir / "artifacts")
    if url.startswith("file://"):
        return LocalStore(url[len("file://"):])
    if url.startswith("s3://"):
        bucket, _, prefix = url[len("s3://"):].partition("/")
        return S3Store(bucket, prefix, endpoint_url=os.environ.get("AGENTFABRIC_S3_ENDPOINT_URL"),
                       region=os.environ.get("AGENTFABRIC_S3_REGION"))
    raise ArtifactError("AGENTFABRIC_ARTIFACT_STORE must start with file:// or s3://")


# ------------------------------------------------------------------------------------------------ run working copies
class RunFiles:
    """Binds a settings object to the artifact store and the local working-copy cache."""

    def __init__(self, settings, store=None):
        self.settings = settings
        self.store = store or open_store(settings)

    def work_dir(self, workspace, run_id):
        _check_workspace(workspace)
        return self.settings.runs_dir / workspace / run_id

    def seal(self, workspace, run_dir):
        """Pack and publish ``run_dir``. Returns ``(sha256, size, manifest)``. Safe to repeat."""
        with tempfile.TemporaryDirectory(dir=self.settings.data_dir) as scratch:
            path, sha, size, manifest = pack(run_dir, scratch)
            self.store.put(workspace, path, sha)
        (Path(run_dir) / SEAL_MARKER).write_text(sha)
        return sha, size, manifest

    def ensure_local(self, row):
        """Path of this run's files on THIS host, rebuilding them from the sealed bundle when absent or stale.

        Runs that are not sealed yet (in flight) or predate bundles use the working copy as-is."""
        workspace, run_id, sha = row["workspace_id"], row["id"], row["bundle_sha256"]
        local = self.work_dir(workspace, run_id)
        if not sha:
            return local
        if local.exists() and (local / SEAL_MARKER).exists() and (local / SEAL_MARKER).read_text().strip() == sha:
            return local
        staging = Path(tempfile.mkdtemp(dir=self.settings.runs_dir, prefix=".materialize-"))
        try:
            bundle = staging / "bundle.tar"
            self.store.get_to(workspace, sha, bundle)
            tree = staging / "tree"
            tree.mkdir()
            unpack(bundle, tree)
            (tree / SEAL_MARKER).write_text(sha)
            local.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if local.exists():  # a stale or unsealed working copy from a different attempt: set it aside, never merge
                shutil.move(str(local), str(staging / f"replaced-{int(time.time())}"))
            try:
                os.rename(tree, local)
            except OSError:  # another thread materialised it first; theirs is verified too
                if not local.exists():
                    raise
            return local
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def orphans(self, referenced):
        """Objects in the store that no run references (crash between publish and registration)."""
        return sorted(item for item in self.store.list() if item not in referenced)
