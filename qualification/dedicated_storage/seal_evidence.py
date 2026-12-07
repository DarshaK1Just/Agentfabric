"""Create a checksummed, secret-screened portable archive of one campaign."""

import argparse
import hashlib
import io
import tarfile
from pathlib import Path
from urllib.parse import urlsplit


def sha(data):
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True, help="existing campaign or probe evidence directory")
    parser.add_argument("--out", type=Path, required=True, help="new .tar.gz path")
    parser.add_argument("--admin-url-file", type=Path, help="private PostgreSQL URL, for secret screening")
    args = parser.parse_args()
    root = args.run.resolve(strict=True)
    out = args.out.resolve()
    if out.exists() or out == root or root in out.parents:
        raise FileExistsError("archive must be new and outside the run directory")
    secrets = []
    if args.admin_url_file:
        parts = urlsplit(args.admin_url_file.read_text().strip())
        if parts.password:
            secrets.append(parts.password.encode())
    for private in root.rglob("private_operator.env"):
        for line in private.read_bytes().splitlines():
            if b"=" in line:
                secrets.append(line.split(b"=", 1)[1].strip())
    allowed = {".json", ".jsonl", ".log", ".py", ".md"}
    files = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in allowed:
            continue
        rel = path.relative_to(root)
        if any(part.startswith("private") or part == "__pycache__" for part in rel.parts):
            continue
        content = path.read_bytes()
        if any(secret and secret in content for secret in secrets):
            raise RuntimeError("secret in otherwise eligible file: " + str(rel))
        files.append((rel, content))
    if not files:
        raise ValueError("no eligible evidence files")
    files.sort(key=lambda item: str(item[0]))
    manifest = "".join(f"{sha(content)}  {rel}\n" for rel, content in files).encode()
    with tarfile.open(out, "x:gz") as archive:
        for rel, content in files:
            meta = tarfile.TarInfo(str(Path(root.name) / rel))
            meta.size = len(content)
            meta.mode = 0o644
            archive.addfile(meta, io.BytesIO(content))
        meta = tarfile.TarInfo(str(Path(root.name) / "SHA256SUMS"))
        meta.size = len(manifest)
        meta.mode = 0o644
        archive.addfile(meta, io.BytesIO(manifest))
    with tarfile.open(out, "r:gz") as archive:
        for line in archive.extractfile(str(Path(root.name) / "SHA256SUMS")).read().decode().splitlines():
            digest, rel = line.split("  ", 1)
            if sha(archive.extractfile(str(Path(root.name) / rel)).read()) != digest:
                raise RuntimeError("archive verification failed: " + rel)
    print(f"{sha(out.read_bytes())}  {out} ({len(files)} evidence files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
