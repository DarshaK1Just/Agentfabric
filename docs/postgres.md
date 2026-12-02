# PostgreSQL control plane (Phase G, first slice)

The Studio control plane (workspaces, keys, jobs, runs, evidence, incidents, contracts, release checks, action
requests, audit log) can run on PostgreSQL instead of SQLite.

```bash
pip install -r requirements-postgres.lock
export AGENTFABRIC_DATABASE_URL='postgresql://USER:PASSWORD@HOST:5432/agentfabric?sslmode=require'
python -m agentfabric.studio serve        # and `... worker`, same variable
```

When the variable is unset nothing changes: SQLite in `AGENTFABRIC_DATA_DIR/studio.db`.
In `AGENTFABRIC_ENV=production` a non-loopback URL without `sslmode=require` (or `verify-ca` / `verify-full`) is refused
at boot. The URL is never printed or returned by the API.

## Moving an existing install

```bash
export AGENTFABRIC_DATABASE_URL='postgresql://...'    # an EMPTY database
python -m agentfabric.studio migrate-to-postgres --data-dir /path/to/data
```

One transaction. The target must be empty, the source is opened read-only, and every table is verified by row count and an
order-independent row digest computed on both sides; any mismatch rolls the target back to empty. A second run refuses.
Execution journals and run directories are **not** in the database: copy `AGENTFABRIC_DATA_DIR/runs` yourself.

## What is verified (and how)

| Claim | Evidence |
|---|---|
| The whole Studio suite passes on PostgreSQL 16 | CI job `studio`, step "Studio tests on PostgreSQL" (every test in its own schema) |
| Migrations 1-7 apply; simultaneous first starts migrate exactly once; a failed migration leaves no partial schema | `studio_tests/test_postgres.py::ConcurrencyTests` |
| A job is claimed by exactly one of 8 competing workers (24 jobs) | same file |
| Write transactions are serialised like SQLite `BEGIN IMMEDIATE` | same file |
| A real control plane (worker-run scenario, ingestion, audit) moves intact and serves the same run view and evidence digest | `DataMigrationTests` |

## Known limits (not hidden)

* **Writes are serialised across the whole database** by one advisory lock, to preserve the SQLite-era correctness
  arguments. This bounds write throughput. Finer-grained locking (`FOR UPDATE SKIP LOCKED` job claim, per-workspace
  locks) is future work and needs its own tests.
* **One connection per request**, no pool. Put PgBouncer (transaction mode is fine: the code uses explicit transactions
  and no session state) in front for real traffic.
* **Journals and run directories stay on the local filesystem.** A multi-host deployment needs shared storage for
  `AGENTFABRIC_DATA_DIR`; this change does not provide it.
* **Collation:** PostgreSQL uses the database collation for `ORDER BY` on text. Ordering columns are ISO timestamps and
  ids, which sort identically in any collation, but no test deliberately varies the collation.
* Tested on PostgreSQL 16 only. Not load-tested. Backup/restore (`pg_dump`) is not exercised by tests.
* Not part of this slice: tenant-isolation hardening beyond the existing workspace scoping, secret encryption at rest,
  per-workspace rate limits.
