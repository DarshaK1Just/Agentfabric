# Branch disposition — 2026-12-07

The canonical backend base is `966d5982eee3f54533d857e4d5edd5a2f9e9579f`. The canonical Studio base is `fbbdce4223f23cfa2ec2f8f68b340bfab1215824`. This record covers the fetched remote tips at consolidation time; the private archive manifest also records local refs, stashes, dirty work and checksums. No branch deletion is implied by this classification.

| History | Disposition | Reason |
| --- | --- | --- |
| Backend M1, M2, M3, M4, evidence gaps, `dev/phase-*` (except freeze), `feat/f03`, `feat/s01–s07`, runner protocol, S02 review, `fix/unified-release-hardening`, PR #17 | Already incorporated | Each remote tip is an ancestor of the accepted backend candidate. |
| Backend PR #23 `d9019741a8adaebadbb75e0e0256a1cea7a6e830` | Diagnostic code selected | Opt-in synchronized diagnostics were cherry-picked; not enabled by default. Raw research stays archived. |
| Backend PR #24 `766dcd491db5d98cd443de6f13ff7a625e2b6b83` | Unqualified runtime; documentation/tooling selected | Its scoped observation transaction improved a controlled lock hold, but failed physical-storage latency qualification. Runtime/migration 24 are **not** in the canonical branch. Reports and portable dedicated-storage tooling are preserved. |
| Backend `codex/s00-engineering-foundation`, local `feat/s02-postgres-distributed-runtime`, `feat/s02-postgres-runtime-darshak-review` | Historical research archived | Unique older source and review commits predate the accepted implementation; do not restore obsolete runtime. Dirty local S02 worktree and its unpublished commits remain intact and privately backed up. |
| Backend `dev/phase-h-freeze` | Probe already incorporated; handoff archived | Its unique freeze-probe file has identical content in the accepted candidate. Earlier handoff text is superseded. |
| Studio PR #5 `integration/unified-runner-ui` and PR #6 `fix/unified-release-hardening` | Merged into Studio consolidation | History-preserving merge retains artifact visibility, read-only proxy restrictions, provenance and browser coverage alongside PR #7. |
| Studio PR #7 `codex/m5-integrated-studio` | Canonical base | Integrated connector and investigation experience. |
| Other Studio `dev/phase-*`, `integration/live-backend` | Already incorporated | Remote tips are ancestors of PR #7. |
| Go Runner assembly `ead77ac9f9a190a812c860cd714f5dbe8d41bc5e`, source `0d26eed8b58c5b6d949c8e00686e9576934dc3cd` | Retain separate source project | No remote is configured; full local history and tags are in a verified private bundle. |

Private recovery archive: `/home/ai/Documents/ChatGPT/AgentFabric-Repository-Consolidation-Archive-2026-12-07`. It contains `backend-all.bundle`, `studio-all.bundle`, `go-runner-all.bundle`, ref snapshots, the dirty S02 patch/source tar and checksums. Bundles were independently mirror-cloned and their key source revisions resolved. Do not push the private dirty-work backup or raw research artifacts to public GitHub.

At the initial archival checkpoint, neither main nor any remote development branch had been modified or deleted. Cleanup requires both canonical main merges and verification first. Final branch and PR disposition is recorded in the checksummed release package after cleanup.
