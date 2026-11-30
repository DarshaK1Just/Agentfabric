# Local synthetic receipts and durable uncertainty

Pure-only admission and worker selection remain the defaults. An explicitly
opened `PostgresStore(dsn, synthetic_effects=True)` also admits definitions
whose effect steps bind `local-receipt` version `1`. Pure and synthetic
steps may share a definition. The local example binds that tool to a separate
SQLite receipt ledger. Tool registration is trusted Python code, so the
allowlist is an adapter contract rather than a sandbox.

On a fresh disposable PostgreSQL database with the documented local DSN and
psycopg installed, use a new ledger path:

```sh
python -m examples.pg_pure init
dir=$(mktemp -d)
python -m examples.pg_local_receipt init-ledger "$dir/receipts.db" demo sample
python -m examples.pg_local_receipt submit "$dir/receipts.db" demo sample
python -m examples.pg_local_receipt worker "$dir/receipts.db" demo sample
python -m examples.pg_pure inspect demo sample
```

The public reducer computes the stable effect key. The runner commits
EffectIntent before entering the callback. If the worker dies before that commit,
a replacement may make the first call. Once an intent is durable, takeover of
an interrupted effect appends EffectUncertain and parks the entire run. A
callback failure also parks it. The run row binds the effect requirement at
admission and updates the held marker with the journal event and projection in
one fenced transaction. Both named and automatic claims exclude held rows;
default workers also exclude effect-bearing definitions. A selected row's
markers are compared with full replay before the claim commits. Independent
inspection verifies them even on held rows. A parked run releases its store's
live handle for other eligible work.

A callback may still produce the first receipt after its lease expires. Its
result cannot commit with the old fence. An empty ledger cannot establish
nonapplication. The local ledger records physical calls and receipts without
deduplicating them. Recovery never redispatches an uncertain effect, and
PostgreSQL rejects both runtime resolution and direct EffectResolved appends.
There is no operator release, automatic retry or production effect adapter.

## Upgrade from the scheduler checkpoint

Stop all old clients before enabling this slice. Earlier worker versions do
not understand the new eligibility markers. Apply the following once to a
database provisioned by `0367dbce45e9ef7fd3860ebf78e5a8fd44414b2b`.
That revision admitted only pure definitions, so both defaults are correct for
all existing runs. Initialization of a fresh database creates both fields.

```sql
ALTER TABLE af_public_pure_v1.runs
  ADD COLUMN requires_effect boolean NOT NULL DEFAULT false,
  ADD COLUMN held boolean NOT NULL DEFAULT false;
```

Once effect histories exist, downgrading workers on that database is unsupported.
For a local rollback, retain a pre-upgrade snapshot or use a fresh disposable
database with the prior bundle. The destructive restart tests require a fresh
private cluster with its own pg_ctl, data directory, port and log supplied by
the disposable cluster runner.
