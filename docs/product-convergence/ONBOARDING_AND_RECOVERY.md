# Local customer demonstration and recovery

This is a disposable, synthetic-data demonstration. Use the source revisions in `RELEASE_CANDIDATE.md`; keep the frozen release and unrelated port 8787 stack untouched. Choose another free loopback port. The Go Runner is an independent frozen component and is not needed to demonstrate read-only connector verification.

For the final V1 package, first run `sha256sum -c SHA256SUMS` inside the package directory, then compare the backend, Studio and Go assembly heads and the separate runner-source ancestor and binary checksum in `RELEASE_MANIFEST.json`. Extract source archives into separate disposable directories. Confirm Studio `contracts/BACKEND_REF` equals the packaged backend head and the two OpenAPI files have identical hashes. The package performs no deployment or database migration by itself. `FINAL_V1_QUALIFICATION.md` states the finite release gates and raw evidence archive hash.

## Prepare

1. Create a private, empty data directory and install the backend from its pinned source. Run `python -m agentfabric.studio bootstrap --workspace demo --data-dir <private-data-dir> --env-file <private-0600-key-file>`. Keep the key file outside every checkout and never print it in logs.
2. Start the API on loopback with `python -m agentfabric.studio serve --host 127.0.0.1 --port <free-port> --data-dir <private-data-dir>`. Start a worker only for authoritative jobs. Configure the Studio server with its `.env.example` variables: loopback `AGENTFABRIC_API_URL`, the operator key read from the private key file, a local Studio password and a fresh session secret of at least 16 characters. Do not put credentials in browser variables or the source tree.
3. Build and start the pinned Studio source. Sign in through `/login`; the same-origin proxy must report backend capabilities. A backend error, missing key or 429 should remain visible as an error, without example evidence substituted.

## Customer journey

1. On **Connections**, create an SDK/native connection or a schema-valid built-in ecosystem connector. Read its distinct discovery, authentication, exchange and verifier-authority states. Run a health check, then a pull where the provider is locally authorized; a health check alone does not promote authority.
2. Export a genuine SDK OTLP capture to the backend. On **Investigate**, enter its trace ID. Observe span relationships, incident signal, a rule-based hypothesis, uncertainty and explicit evidence gaps. A telemetry success claim still has an unverified business outcome.
3. Establish a connector's verifier authority and create a trace binding with the provider object, ID attribute, field and expected value. Select that binding. Create a read-only verification plan, inspect `can_run` and `blocked_by`, explicitly approve one step, then execute it. The independent outcome and immutable verification-evidence ID should appear separately from the unchanged telemetry observation.
4. Update the intelligence projection if it reports pending traces. Review predicted, observed and experimental change impact independently; observational regressions do not establish causality. Review improvement suggestions as proposals, then validate any correction using the existing Test Lab and release-assurance checks.

`python -m examples.unified_reliability_demo` is the deterministic local proof of this journey using a disposable provider double. Its result establishes mechanics and authority separation, not a real external provider integration.

## Backup, recovery and rollback

- Before a change, stop writers for a consistent rollback point and take an encrypted backup: `python -m agentfabric.studio backup --encrypt --to <private-backup-file> --data-dir <private-data-dir>`. Supply `AGENTFABRIC_BACKUP_KEYS` through a private environment mechanism, never a command line in shared shell history. Check with `python -m agentfabric.studio verify-backup <private-backup-file>` under the same private key environment.
- Restore only into a separate empty disposable target: `python -m agentfabric.studio restore <private-backup-file> --data-dir <new-empty-data-dir>`. Verify migration digest, workspace identity, trace integrity, connector observations, verification evidence, binding validity and authoritative replay before switching local endpoints.
- Roll back the Studio source to its pinned earlier revision without altering evidence. A schema rollback is **not** automatic; use a verified pre-upgrade backup and an isolated target rather than attempting a down migration. Stop API and worker traffic before endpoint switch. Never overwrite the frozen `ead77ac` release.
- For a SQLite→PostgreSQL cutover, stop API and workers before `migrate-to-postgres`. The copy now pins one SQLite read snapshot and refuses a source change observed during the copy; it does not substitute for an exclusive cutover window.
- PostgreSQL physical durability and backup recovery require separate storage-level qualification. A successful readback from a live process is not crash durability.

The V1 disposable drill restarted a task-owned PostgreSQL instance, compared 50 acknowledged trace payload hashes and integrity checks, terminated a separate open transaction and observed rollback, then verified an encrypted backup and restored one four-span trace into an empty PostgreSQL target behind a fresh API. One HTTP verification GET after restart failed with a connection reset. The corrective release checks every pooled PostgreSQL connection before reuse and passed a focused first-checkout restart test after database readiness; it does not retry consequential SQL. Wait for readiness and keep errors visible during a real cutover. The drill did not prove recovery of uncertain external effects or a full physical crash of every acknowledged trace; those checks remain for independent acceptance.
