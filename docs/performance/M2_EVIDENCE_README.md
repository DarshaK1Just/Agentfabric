# M2 raw evidence package

`evidence/m2-physical-2026-12-03.tar.gz` contains 440 files from the physical-storage M2 campaign: every baseline, scoped-lock regression, coalescing-only, set-based, 10K and 100K trial; the separate query corpus; and the 500/s local reference run. It includes unfiltered per-request JSONL, post-run readbacks and verifications, summaries, environment snapshots, PostgreSQL wait samples where enabled, resource measurements and API logs. The original pre-M2 six 10K files remain unchanged in the research workspace `AgentFabric-Ecosystem-Research/RAW_RESULTS`; earlier driver-reference evidence remains under `docs/performance/evidence/`.

The package excludes `PERFORMANCE_RAW/m2_runtime/`, its credential file and task-owned PostgreSQL data directory. A scan for connection URLs and bearer-token markers found no hits in packaged files. `M2_RAW_SHA256SUMS` lists every member's digest relative to the archive root; `M2_EVIDENCE_PACKAGE_SHA256` records the compressed package digest. The archive was re-opened and all 440 members were rehashed against the manifest.

Verification from `docs/performance/`:

```sh
sha256sum -c M2_EVIDENCE_PACKAGE_SHA256
mkdir -p /tmp/agentfabric-m2-evidence
tar -xzf evidence/m2-physical-2026-12-03.tar.gz -C /tmp/agentfabric-m2-evidence
(cd /tmp/agentfabric-m2-evidence && sha256sum -c /absolute/path/to/docs/performance/M2_RAW_SHA256SUMS)
```

The last command uses the actual absolute path to `M2_RAW_SHA256SUMS` in a local checkout. The archive includes failures and unqualified trials. `source` in pre-`558d5a5` summaries was captured at trial end; report-only commits during the first bulk 10K and the 100K trial changed that metadata. The API source tree at `9c3ddb7`, `6b7a29c` and `10da613` is the identical Git tree `1c1e5d98c6e9f2ef40c60fcc1928d7cd577eedf3`. See `SCALE_QUALIFICATION.md` for this limitation and the adverse 100K result.
