# Durable storage, portable artifacts and disaster recovery

## Model

| What | Where | Mutable? |
|---|---|---|
| Workspaces, keys, jobs, runs, evidence rows, audit log, artifact registry (`runs.bundle_sha256`) | SQLite or PostgreSQL | yes, transactional |
| A completed run's journal, provider ledgers, call log, harness log | **sealed bundle** in an artifact store | never: written once, addressed by SHA-256 |
| `AGENTFABRIC_DATA_DIR/runs/<workspace>/<run>` | working copy / cache on one host | disposable: rebuilt from the bundle on demand |

Object storage is never used as a database. Registering a bundle is a database transaction fenced by the job lease.

```bash
AGENTFABRIC_ARTIFACT_STORE=file:///srv/agentfabric/artifacts        # default: <data dir>/artifacts
AGENTFABRIC_ARTIFACT_STORE=s3://bucket/prefix                       # needs requirements/s3.lock
AGENTFABRIC_S3_ENDPOINT_URL=https://minio.internal:9000             # optional, for S3-compatible servers
AGENTFABRIC_S3_REGION=us-east-1                                     # optional; credentials: the standard AWS chain
```

Every API and worker process must see the same database and the same store. They do **not** need to share a data directory.

## Guarantees

* **Identity and tenancy:** key `<workspace>/sha256/<hex>`. Another workspace cannot read it, and identifiers are validated
  (no `..`, no separators, lowercase hex only).
* **Atomic publication:** local store = temp file + fsync + rename; S3 = one PUT with `ChecksumSHA256`. A partial upload is
  never visible under its final key. Duplicate publication and lost responses are no-ops by construction.
* **Crash recovery:** publication happens *before* the registering transaction. A crash in between leaves an orphan object
  (harmless, listable), never a run pointing at unstored files.
* **Integrity on every read:** the bytes are re-hashed, every extracted file is checked against the manifest, and archives are
  extracted with traversal / symlink / size / file-count limits. Missing and corrupt objects are distinct errors
  (`503 artifact_missing`, `422 artifact_corrupt`); run views then report `trusted: false` with the problem named.
* **No absolute paths:** the working-copy location is computed from this host's settings; `runs.run_dir` is informational only.

## Not provided (be aware)

* **No cross-host resume of an unsealed run.** In-flight journal state is host-local until sealing. If a lease lapses and the
  retry lands on a host that lacks that state, the run is refused (`RunStateUnavailable`, job `failed`, run `abandoned`) instead
  of re-executing and risking a repeated external effect. A retry on the same host resumes as before. Effect-intent persistence
  that would allow safe cross-host resume is Milestone 3.
* The S3 server is trusted to store what it acknowledges; we re-hash on read. Against a REAL S3-compatible server (MinIO in a
  disposable container, `studio_tests/optional_minio.py`, opt-in because MinIO no longer publishes its image on Docker Hub so CI
  cannot pull it reproducibly) the store contract passes, the service rejects a PUT whose bytes do not match `ChecksumSHA256`
  (`XAmzContentChecksumMismatch`), and two environments with no shared files serve and verify one run through a real bucket.
  The default suite uses moto, which does not enforce checksums. Not verified: AWS S3 itself, IAM policies, multi-region.
* Orphans are listed (`RunFiles.orphans`) but there is no automatic garbage collection yet.

## Backup and restore

```bash
python -m agentfabric.studio backup --to /backups/af-2026-12-02        # consistent snapshot: rows + referenced bundles
python -m agentfabric.studio verify-backup /backups/af-2026-12-02       # re-derives every hash and row digest
python -m agentfabric.studio restore /backups/af-2026-12-02             # into an EMPTY control plane + store (either engine)
python -m agentfabric.studio seal-runs                                  # publish bundles for runs that predate sealed bundles
```

Rows are read in one snapshot transaction; bundles are immutable, so everything the snapshot references can be copied after it.
`restore` verifies the backup first, publishes bundles before the database transaction, verifies per-table digests after,
refuses a non-empty target, and a refused or failed restore leaves the target empty. The backup holds customer evidence and
key hashes: it is created `0700` and is **not encrypted** by this tool.
Cross-engine restore (SQLite backup -> PostgreSQL and the reverse) is tested.

Measured recovery time on the test dataset is recorded in `IMPLEMENTATION_STATUS.md`; it is a small dataset and not a capacity claim.
