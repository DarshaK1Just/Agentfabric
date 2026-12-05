"""Build a checksummed local RC from clean, pinned Git checkouts and sealed evidence.

No network, credentials, containers, deployment or database changes. The frozen Go
Runner checkout is archived byte-for-byte at its current assembly commit.
"""

import argparse
import gzip
import hashlib
import json
import shutil
import subprocess
from pathlib import Path


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def clean_head(repo: Path) -> str:
    if git(repo, "status", "--porcelain"):
        raise ValueError(f"checkout is dirty: {repo}")
    return git(repo, "rev-parse", "HEAD")


def archive(repo: Path, revision: str, destination: Path, prefix: str) -> str:
    raw = subprocess.check_output(["git", "-C", str(repo), "archive", "--format=tar", f"--prefix={prefix}/", revision])
    with destination.open("wb") as out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=0) as compressor:
            compressor.write(raw)
    return hashlib.sha256(destination.read_bytes()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", type=Path, required=True)
    parser.add_argument("--studio", type=Path, required=True)
    parser.add_argument("--go-runner", type=Path, required=True)
    parser.add_argument("--go-binary", type=Path, required=True)
    parser.add_argument("--qualification-evidence", type=Path, required=True)
    parser.add_argument("--corrective-evidence", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    repos = {"backend": args.backend.resolve(), "studio": args.studio.resolve(), "go_runner": args.go_runner.resolve()}
    revisions = {name: clean_head(repo) for name, repo in repos.items()}
    required = {
        "backend": [
            "b239110b433051bafba026319ff5d03cb44edec9",  # M1
            "d341f324a13eaa27d6ad7d914f9d61fe41eb8b25",  # M2
            "f6a7654778e9fa27f4df4c15d774e8afa5094c31",  # M3
            "a2cb0f6eb0c88c21ad6e52258643588d1343ba40",  # M4
            "59a2c3f5c632678f14ade40f77ae0aedf4b26865",  # gaps
        ],
        "go_runner": ["0d26eed8b58c5b6d949c8e00686e9576934dc3cd"],
    }
    for name, ancestors in required.items():
        for ancestor in ancestors:
            subprocess.run(["git", "-C", str(repos[name]), "merge-base", "--is-ancestor", ancestor, revisions[name]], check=True)
    pinned_backend = (repos["studio"] / "contracts/BACKEND_REF").read_text().strip()
    if pinned_backend != revisions["backend"]:
        raise ValueError("Studio BACKEND_REF does not match the exact backend package revision")
    backend_contract = (repos["backend"] / "docs/openapi.json").read_bytes()
    studio_contract = (repos["studio"] / "contracts/openapi.json").read_bytes()
    if backend_contract != studio_contract:
        raise ValueError("Studio OpenAPI snapshot differs from integrated backend")
    output = args.output.resolve()
    if output.exists():
        raise ValueError(f"refusing to overwrite existing package: {output}")
    output.mkdir(parents=True)
    files = {}
    source_archives = {}
    for name, repo in repos.items():
        filename = f"agentfabric-{name}-{revisions[name][:12]}.tar.gz"
        files[filename] = archive(repo, revisions[name], output / filename, name)
        source_archives[filename] = files[filename]
    binary = args.go_binary.resolve()
    if not binary.is_file() or not binary.stat().st_mode & 0o111:
        raise ValueError("the Go Runner binary is missing or not executable")
    binary_name = f"afr-linux-amd64-{revisions['go_runner'][:12]}"
    shutil.copy2(binary, output / binary_name)
    files[binary_name] = hashlib.sha256((output / binary_name).read_bytes()).hexdigest()
    qualification = args.qualification_evidence.resolve()
    if not qualification.is_file():
        raise ValueError("the sealed qualification evidence archive is missing")
    evidence_name = qualification.name
    shutil.copy2(qualification, output / evidence_name)
    files[evidence_name] = hashlib.sha256((output / evidence_name).read_bytes()).hexdigest()
    corrective_evidence = None
    if args.corrective_evidence is not None:
        correction = args.corrective_evidence.resolve()
        if not correction.is_file() or correction.name == evidence_name:
            raise ValueError("corrective evidence must be a distinct existing archive")
        shutil.copy2(correction, output / correction.name)
        files[correction.name] = hashlib.sha256((output / correction.name).read_bytes()).hexdigest()
        corrective_evidence = {"file": correction.name, "sha256": files[correction.name]}

    evidence = repos["backend"] / "docs/performance/evidence/m2-physical-2026-12-03.tar.gz"
    if not evidence.is_file():
        raise ValueError("M2 raw evidence archive is missing")
    files["embedded_m2_evidence_sha256"] = hashlib.sha256(evidence.read_bytes()).hexdigest()
    manifest = {
        "kind": "AgentFabric integrated V1 release candidate, source, runner binary, and synthetic evidence",
        "source_revision_utc": git(repos["backend"], "show", "-s", "--format=%cI", revisions["backend"]),
        "revisions": revisions,
        "go_runner_source_revision": "0d26eed8b58c5b6d949c8e00686e9576934dc3cd",
        "go_runner_assembly_revision": revisions["go_runner"],
        "go_runner_binary": {"file": binary_name, "sha256": files[binary_name],
                             "build_command": "CGO_ENABLED=0 .tools/go/bin/go build -trimpath -buildvcs=false -o bin/afr ./cmd/afr"},
        "qualification_evidence": {"file": evidence_name, "sha256": files[evidence_name]},
        "corrective_evidence": corrective_evidence,
        "archives_sha256": source_archives,
        "embedded_m2_evidence_sha256": files["embedded_m2_evidence_sha256"],
        "release_gate": "local synthetic demonstration passed; restricted pilot blocked; unrestricted production failed qualification",
        "deployment": "none",
    }
    manifest_path = output / "RELEASE_MANIFEST.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    files[manifest_path.name] = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    readme = output / "README.md"
    readme.write_text(
        "# AgentFabric integrated local RC\n\n"
        "Verify with `sha256sum -c SHA256SUMS`, then extract the three source archives into separate directories. "
        "The Go binary is a frozen assembly build; its source ancestor and checksum are separate manifest fields. "
        "The qualification and optional corrective evidence archives preserve synthetic raw requests and unfavorable results; private credentials are excluded. "
        "See backend `docs/product-convergence/RELEASE_CANDIDATE.md` and `ONBOARDING_AND_RECOVERY.md` before starting a disposable local system. "
        "This package does not deploy or certify a customer pilot or production service.\n"
    )
    files[readme.name] = hashlib.sha256(readme.read_bytes()).hexdigest()
    (output / "SHA256SUMS").write_text("".join(
        f"{digest}  {name}\n" for name, digest in sorted(files.items())
        if name.endswith(".tar.gz") or name in {manifest_path.name, readme.name, binary_name}
    ))
    print(json.dumps({"output": str(output), "revisions": revisions, "archives": len(manifest["archives_sha256"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
