# AgentFabric dedicated durable-storage qualification

This package transfers the existing validated open-loop workload to an **authorized, disposable, dedicated Linux host**. It does not change AgentFabric code or durability. The accepted backend is `966d5982eee3f54533d857e4d5edd5a2f9e9579f`; PR #24's corrected runtime is `e8831edd23461fb40d3a862d8e7bf0c65c2042ba`. The failed shared-host trials and their hashes remain in `docs/excellence/FINAL_STORAGE_RECHECK_2026-12-07.md`. Do not run this package on the shared workstation, a production host or metered provider account.

## Host and isolation contract

| Resource | Required qualification setup |
| --- | --- |
| CPU | At least 4 dedicated vCPUs. Limit task-owned PostgreSQL to 2 vCPUs and 2 GiB RAM, as in the failed physical-storage comparison; reserve the rest for one API process, driver, verifier and samplers. Record actual cgroup limits and CPU model. |
| RAM | At least 16 GiB available to the host, with at least 8 GiB available throughout; no active swap-in or swap-out. |
| Storage | At least 100 GiB **free** on a dedicated durable SSD/NVMe ext4 or XFS filesystem before preparation. Keep PostgreSQL data, WAL and raw evidence on this same declared mount; stop before free space falls below 40 GiB. Record drive model, filesystem, mount options, cache/flush behavior and physical device. A tmpfs, overlay-only database or unmounted NTFS volume is not equivalent. |
| PostgreSQL | Version 16.15 preferred. `fsync=on`, `synchronous_commit=on`, `full_page_writes=on`; use the **same instance and settings** sequentially for both revisions. Reference settings: `max_connections=50`, `shared_buffers=256MB`, `max_wal_size=512MB`. Capture all settings and PostgreSQL server version. The supplied admin role needs `CREATE DATABASE`; every run creates new uniquely named databases and never drops them. |
| Process isolation | No other load tests, large builds, backups, compactions, index maintenance, unrelated database workloads or host-wide I/O jobs during baseline, probe and paired trials. Do not stop unrelated services to create this condition. Record any unavoidable background work; if substantial, mark comparison contaminated. |

**Budget:** the representative storage probe writes about 0.45 GiB over ten minutes with a 1-GiB cap. Six short paired trials offer 6,000 requests and about 26,844 spans. Six sustained paired trials, only after the short gate, offer 600,000 requests and about 2.7 million spans; at the prior 4,474-spans-per-1,000 corpus ratio and roughly 2.3 KiB database plus 2.8 KiB WAL per span, this is approximately 6.2 GiB database growth and 7.5 GiB cumulative WAL writes before retention, checkpoints, temporary files and safety margin. The package keeps all databases and raw evidence. Reserve **up to twelve hours** for the full paired 100K program and sequential exhaustive verification; each ingestion trial is capped at one hour and each sustained verifier at one hour. Stop on the first candidate failure. These are estimates, not guaranteed consumption or achieved capacity.

## Prepare the dedicated host

1. Install Python 3.11+, PostgreSQL 16.15, Git and a task-owned PostgreSQL service/container on the dedicated physical mount. No production service may share the mount or device. Install benchmark, Studio, PostgreSQL and secrets dependencies from the repository lock files in one virtual environment.
2. Obtain both exact commits in **separate clean checkouts**. For example, after cloning the repository once, use `git worktree add --detach /srv/af-baseline 966d5982eee3f54533d857e4d5edd5a2f9e9579f` and `git worktree add --detach /srv/af-candidate e8831edd23461fb40d3a862d8e7bf0c65c2042ba`. The runner rejects any other HEAD or dirty checkout.
3. Transfer the existing native OTLP corpus. Its required SHA-256 is `224a9b919149761b042ceaf76a1536beed269edb6f9922bd0671831758f70f33`. Do not regenerate it. Place the PostgreSQL `CREATE DATABASE` URL in a task-owned mode-0600 file outside the portable evidence archive. Do not put credentials in command arguments or output.
4. Confirm the PostgreSQL data directory and WAL physically reside on the declared mount, the 2-vCPU/2-GiB database limit is applied, durability settings are on, free disk is at least 100 GiB, and no competing host workloads are active. Create the task-owned evidence parent directory and record a 60-second idle disk/CPU/pressure baseline before load with `idle_baseline.py`. This operator check is required because a URL alone cannot prove where a container stores its WAL.

Example dependency installation from the candidate checkout:

```bash
python3.11 -m venv /srv/af-venv
/srv/af-venv/bin/pip install -r /srv/af-candidate/requirements-studio.lock -r /srv/af-candidate/requirements-postgres.lock -r /srv/af-candidate/requirements-secrets.lock -r /srv/af-candidate/requirements-benchmark.lock
```

Use the package's actual location as `PKG` in these examples. The `plan` commands are read-only and can be run before host authorization:

```bash
/srv/af-venv/bin/python "$PKG/run_campaign.py" plan
/srv/af-venv/bin/python "$PKG/storage_probe.py" --plan --storage-path /mnt/af-durable --out /mnt/af-durable/evidence/probe
```

Once the exclusive dedicated window is confirmed, run the ten-minute device/filesystem probe. It writes a synthetic 16-KiB record and fsyncs at 40/s, extends a file by 1 MiB every ten seconds, records per-operation and per-second device evidence, caps payload at 1 GiB and removes only its own disposable payload file. A low probe tail does **not** prove PostgreSQL will pass.

```bash
/srv/af-venv/bin/python "$PKG/idle_baseline.py" --storage-path /mnt/af-durable --out /mnt/af-durable/evidence/idle-baseline.jsonl
/srv/af-venv/bin/python "$PKG/storage_probe.py" --storage-path /mnt/af-durable --out /mnt/af-durable/evidence/probe --execute --exclusive
```

Run three alternating paired short comparisons. The same candidate benchmark driver and verifier serve both API revisions; the accepted baseline lacks the newer stop-file and diagnostic-sampler code. Application commit identity is recorded separately in each `environment.json`. Each variant uses a fresh database, one API process, a 20-connection pool, the same rate-limit override, 1,000 OTLP offers at 40/s, eight senders, queue 200 and five-second timeout. Candidate failure stops progression immediately. The accepted baseline is measured even when it fails; unfavorable results remain in the new evidence directory.

```bash
/srv/af-venv/bin/python "$PKG/run_campaign.py" short \
  --baseline-root /srv/af-baseline --candidate-root /srv/af-candidate \
  --corpus /srv/af-input/otlp_traces.jsonl.gz --admin-url-file /srv/af-private/admin-url \
  --storage-path /mnt/af-durable --out /mnt/af-durable/evidence/short-001 \
  --python /srv/af-venv/bin/python --execute --exclusive
```

**Short gate:** all three candidate trials must have zero unsent/timeouts/unexpected rejections, all acknowledged spans verified with zero mismatch, p95 ≤50 ms, p99 ≤150 ms and p99.9 ≤500 ms. Review raw arrival-delay curves for sustained backlog. The runner enforces accounting and latency automatically and stops after the first failed candidate trial. Before a sustained run, write `arrival_review.json` in the short evidence directory with a real reviewer name and `"no_sustained_arrival_backlog": true` **only if the raw timestamps support it**. Do not manufacture a passing review.

Only then run the unchanged 100K/40 workload. The runner requires the successful short evidence and review, retains all raw failures and applies the same resource guards. Three comparable candidate sustained trials are needed for a positive qualification claim. The runner's `phase_result.json` is a machine result; inspect schedule curves, visibility, background I/O, PostgreSQL waits and resource traces before any release verdict.

```bash
/srv/af-venv/bin/python "$PKG/run_campaign.py" sustained \
  --baseline-root /srv/af-baseline --candidate-root /srv/af-candidate \
  --corpus /srv/af-input/otlp_traces.jsonl.gz --admin-url-file /srv/af-private/admin-url \
  --storage-path /mnt/af-durable --out /mnt/af-durable/evidence/sustained-001 \
  --short-evidence /mnt/af-durable/evidence/short-001 \
  --python /srv/af-venv/bin/python --execute --exclusive
```

Each run retains per-request offers, timing and readbacks; PostgreSQL WAL/checkpoint/wait and host I/O samples; transaction age/idle-in-transaction and **declared storage-device I/O** samples; exact revisions, schema, resources and database growth. The repository's generic sampler also records the host root device, which may differ from the declared PostgreSQL mount; use `transaction_samples.jsonl` for the declared device. No API log or credentials enter the portable archive. `seal_evidence.py` screens task-owned private values and verifies every archived file hash:

```bash
/srv/af-venv/bin/python "$PKG/seal_evidence.py" --run /mnt/af-durable/evidence/short-001 \
  --out /mnt/af-durable/evidence/short-001.tar.gz --admin-url-file /srv/af-private/admin-url
```

## Attribution and release gate

Correlate request UTC IDs and monotonic durations with PostgreSQL WALSync/WALWrite, device write latency, I/O pressure and transaction-age samples. The baseline has no in-process pool-wait timing hook. The candidate has an opt-in hook, but enabling it would create unequal diagnostic overhead; therefore **baseline pool wait remains unmeasured directly** in the paired run. If the paired trials reveal an application-level issue, run one separately labeled candidate diagnostic trial with `AGENTFABRIC_DIAGNOSTIC_LOG`, keeping it out of the comparison. Do not infer pool wait from total request duration.

After a successful sustained gate, separately verify control-plane admission and lease renewal latency under ingestion, full authoritative execution overlap, receipt-publication crash recovery, migration 24 and encrypted restore/rollback using the existing focused suites and independent oracles. They are not proven by span readback. Independent AF-A/H and GR acceptance, intelligence, genuine integrations and customer validation retain their own gates. A release candidate may be proposed only after these checks and CI pass. A failure or contaminated environment remains FAIL/BLOCKED; do not change queue, rate, fsync or acknowledgement semantics to obtain a favorable run.
