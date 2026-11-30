# Named pure runs on PostgreSQL

This local candidate extends public S01 commit `cd22eaa6f5375e8454cf485668410a16c3b545f0`.
Use a fresh disposable database with schema-creation permission and Python 3.11+
with psycopg 3 available. The integration run used psycopg 3.3.9 and PostgreSQL
17.12 on loopback. Ordinary SQLite execution still needs only the standard library.

## Run the example

Set `AGENTFABRIC_S02_DSN` to the disposable database connection string in your
environment. From the checkout run each command in a separate process.

```sh
python -m examples.pg_pure init
python -m examples.pg_pure submit demo pure-1
python -m examples.pg_pure worker demo pure-1
python -m examples.pg_pure inspect demo pure-1
```

Initialization creates the dedicated schema `af_public_pure_v1` and fails if it
already exists. To repeat, provision another disposable database or submit a new
run ID to the initialized one. There is no implicit reset or SQLite migration.
For the example, inspection returns sequence 3, status succeeded and result 42.
Only the worker registers a tool. Pure callbacks must be safe to repeat after
interruption, including overlap with an expired worker.

## Storage boundary

`Runtime.from_store` takes ownership of a store in its creating thread/process.
Admission uses the public namespace/run key, normalized definition and canonical
inputs. The unique key arbitrates concurrent inserts. The winner publishes the
initial event, projection and unclaimed run row in one transaction. A duplicate
reads and verifies the winner in a fresh READ COMMITTED statement.

A worker calls `store.claim(namespace, run_id, seconds)` then `runtime.run`.
The named row stores owner, monotonically increasing fence and database-time
expiry. A store retains one live claim. While its current run is unfinished and
the owner and fence still match an unexpired lease, another claim returns
`None` and preserves the handle. After completion, expiry or takeover, the
same store can claim another eligible run. The conditional UPDATE reads the
prior key in the same statement using database time. It only locks the target
row for update. The store is thread-confined and offers no lease renewal;
a retired fence cannot become current again. Every append locks that row and verifies the predecessor. The final
conditional update checks the fence and expiry again, commits the public event
and projection together and marks terminal work ineligible for future claims.
The worker holds no transaction across a callback. A stale callback may finish
computing but its result cannot commit.

Reads lock the run row while reading its journal. Full replay checks the same
canonical encoding, event chain, reducer and projection as SQLite. This prototype
also verifies full history at every append. Work per append grows with history
length. PostgreSQL checkpoints, continuous scheduling, retry policy, lease renewal,
backpressure, an operator path and remote authentication remain open. Default admission rejects effect steps. The [local synthetic receipt mode](s02-local-receipt.md)
requires explicit opt-in. This slice supplies no S02 acceptance or throughput claim.

## Verification

```sh
env -u AGENTFABRIC_S02_DSN make verify demo
# With a fresh disposable database and the optional driver
python -m unittest -v integration.public_pg
```

The no-DB command passed 112 tests, compilation and the SQLite demo. At the preceding named-claim checkpoint, nine database
tests covered concurrent admissions, mixed-effect rejection, conditional sequence,
expired-owner replacement, rollback on database failure, and cross-backend state
and event equality. A paused old callback finished after takeover and failed to
publish. The lease lifecycle cases cover live rejection, terminal reuse, expiry and supersession.
The separate example run restarted PostgreSQL immediately after admission,
resubmitted from a new process, executed once and inspected through full replay.

## One-shot automatic selection

From the checkout, with the optional driver and the disposable DSN configured,
run the following against a fresh database. Each worker invocation takes at
most one run from the specified namespace. The first prints the completed
state (result 42). The second prints JSON null and exits successfully.

```sh
python -m examples.pg_pure init
python -m examples.pg_pure submit demo sample
python -m examples.pg_pure worker-next demo
python -m examples.pg_pure worker-next demo
```

`claim_next(namespace, seconds)` returns `(namespace, run_id, fence)` or
`None`. Selection and fence advancement share one statement and the same run
row used for named claims. A live handle blocks either claim path on that
store. The worker commits the claim before calling the public runtime. Pure
adapters must tolerate recomputation and overlapping attempts without effects.
After a worker dies, database-time expiry makes its unfinished run eligible
again. Only a current fence can publish the result. This pure-only worker excludes effect workflows.

Among visible, unfinished, unlocked eligible runs, selection prefers the earliest
eligibility timestamp. This is the database insertion timestamp for an unclaimed
run and the lease expiry for a previously claimed run. Equal timestamps break by
run ID in C collation. SKIP LOCKED permits another worker to pass a locked row;
global FIFO, starvation freedom and completion order are not guaranteed. An
empty selection can mean eligible work is temporarily locked. The one-shot
worker exits in that case. No polling or automatic retries are built in.

Fresh schemas include the admission timestamp. Before using this candidate with
a database initialized by the preceding candidate, stop its clients and apply
this explicit additive migration once. Existing rows share the migration
transaction's timestamp because their original admission times were not recorded.
Subsequent admissions use the database clock.

```sql
BEGIN;
ALTER TABLE af_public_pure_v1.runs
  ADD COLUMN admitted_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP;
ALTER TABLE af_public_pure_v1.runs
  ALTER COLUMN admitted_at SET DEFAULT clock_timestamp();
COMMIT;
```

The existing primary key supports the namespace restriction. The candidate
sorts eligible rows for each selection. No throughput target or measurement
justifies a further index yet. Lease renewal, retry budgets, backpressure,
checkpoint integration and remote operator authorization remain open.
