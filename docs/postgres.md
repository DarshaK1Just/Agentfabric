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

## Concurrency model (Milestone 1 of the distributed hardening)

* **Job queue is row-locked on PostgreSQL.** `claim` is one `UPDATE ... WHERE id=(SELECT ... FOR UPDATE SKIP LOCKED)`
  in a plain READ COMMITTED transaction; renew, finish, fail and cancel are conditional on the exact owner, epoch,
  `running` status and an unexpired lease. Admission (quota check + insert) is serialised per workspace, not globally.
  Migrations, hash-chained ingestion and the other write paths still take the single database-wide advisory lock.
* **Leases are judged by the database clock** (`clock_timestamp()` / SQLite `julianday('now')`), never a worker's clock.
  Worker heartbeats use the same clock. Worker ids are unique per process (`worker-<pid>-<random>`).
* **Every job kind is renewed continuously** by a `LeaseKeeper` thread on its own connection. A lost lease stops the
  job at its next safe boundary (`check_cancel` raises `StaleLease`) and the worker can no longer record an outcome.
* **Fair admission:** the next job comes from the workspace with the fewest running jobs, oldest first.
* **Bounded pool:** per process, `AGENTFABRIC_DB_POOL_SIZE` (default 20) connections per database URL; a connection
  returned mid-transaction is rolled back; exhaustion raises `PoolExhausted` after 10 s instead of growing. Idle workers
  back off from `AGENTFABRIC_POLL_INTERVAL` to `AGENTFABRIC_MAX_POLL_INTERVAL` (default 1 s) with jitter.

## Known limits (not hidden)

* **Other writes are still serialised database-wide** by one advisory lock (see above). Moving ingestion and the rest
  to finer locks needs per-path tests.
* **The effect boundary is only as fine as the runner's safe boundaries.** A lost lease is detected at the start of a
  scenario run and between evaluation pairs, and the outcome write is fenced. An effect already in flight inside a single
  scenario run is not interrupted; fencing individual tool calls inside the runtime is not done.
* **Graceful shutdown** finishes the current job (bounded by the runner timeout) before the worker exits.
* **Journals and run directories stay on the local filesystem.** A multi-host deployment needs shared storage for
  `AGENTFABRIC_DATA_DIR`; this change does not provide it.
* **Collation:** PostgreSQL uses the database collation for `ORDER BY` on text. Ordering columns are ISO timestamps and
  ids, which sort identically in any collation, but no test deliberately varies the collation.
* Tested on PostgreSQL 16 only. Not load-tested. Backup/restore (`pg_dump`) is not exercised by tests.
* Not part of this slice: tenant-isolation hardening beyond the existing workspace scoping, secret encryption at rest,
  per-workspace rate limits.
