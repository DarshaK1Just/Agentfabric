# V1 corrective release addendum

This addendum follows `FINAL_V1_QUALIFICATION.md`. The accepted M1–M7 runtime, historical raw evidence, frozen `ead77ac` release, and Go assembly are unchanged except for the PostgreSQL pool checkout health check described below. This is one bounded correction cycle. No public deployment or merge occurred.

## Confirmed frontend CI failure

Studio run `47484023115` failed at lint because Prettier required a multiline opening `section` tag in `src/routes/investigate.tsx:37`. The formatting-only correction retains the mobile `[overflow-wrap:anywhere]` rule. Local `bun run verify` passed contract check (78 endpoints, 136 schemas), typecheck, lint (zero errors, six existing warnings), 59 tests, and production build. The final pushed Studio commit and GitHub Actions result are recorded in the external corrective evidence and package manifest.

## Existing 100K trial: no established stall root cause

The sealed 100K/40 trial had 100,000 scheduled offers, 72 unsent, eight timed out with uncertain persistence, and 453,144 acknowledged spans all readback-verified. Request p95/p99/p99.9 was 23.357/86.184/612.789 ms; scheduled-arrival p99.9 was 5,349.627 ms. The append-only per-request evidence shows earlier delay clusters in the 20K, 35K, 55K, 70K and 80K five-thousand-offer bins, then 406 arrivals delayed over one second and all 72 unsent offers in the 90K bin. The 319 host resource samples cover only about 1,591 of the 2,500 seconds. The request rows lack absolute timestamps, so they cannot be joined exactly to those samples. The sealed archive does not contain time-aligned PostgreSQL activity/wait, checkpoint, lock, or pool-wait samples. Host I/O counters include unrelated services.

The stalls and overload are measured; attribution among driver scheduling, API, PostgreSQL and host contention is **unresolved**. Global advisory locking and WAL/checkpoints remain candidates, not findings. No queue increase, durability change, performance optimization, sustained rerun or new load campaign was made. The clean sustained 100K gate remains **FAIL**. Operationally, use only the qualified short local demonstration envelope, monitor scheduled-arrival delay and unsuccessful offers, and do not represent 40 offers/s as a sustained capacity rating.

## PostgreSQL restart correction

The prior restart drill retained all 503,298 spans and 50 sampled trace hashes, but one HTTP read failed with `Connection reset by peer`. The error was observed on the verification GET after the trace GET; the raw HTTP traceback does not by itself prove whether the reset originated in the API or an HTTP connection. The PostgreSQL pool had a confirmed separate vulnerability: it reused connections idle for less than five seconds without a health check, even when PostgreSQL had restarted. A regression first reproduced this exact pool behavior, then passed after making every idle checkout execute `SELECT 1`, discard a broken connection, and open a fresh one. No request SQL is retried, especially no consequential write.

A focused disposable PostgreSQL restart test held an idle pooled connection across restart, waited for independent database readiness, then completed the **first** checkout and `SELECT 1` read successfully. The earlier attempt without a readiness wait failed while PostgreSQL was still starting; this is preserved in the corrective evidence. Readiness remains an explicit operating requirement. The pool adds one database round trip to reused connections, so the historical throughput results do not qualify this new revision for sustained load. The original observed HTTP reset is mitigated at the database pool boundary but an end-to-end API restart replay remains **BLOCKED**.

## Gate matrix

| Gate | Final verdict | Limit |
| --- | --- | --- |
| Studio formatting and local complete frontend verification | PASS | GitHub Actions final result is separately recorded. |
| PostgreSQL stale idle connection regression | PASS | Mocked pool regression and one disposable real restart after readiness. |
| Clean sustained 100K/40 ingestion | FAIL | Historical 72 unsent, eight uncertain timeouts; root cause unproven. |
| Local synthetic customer demonstration | PASS | Historical authenticated desktop/mobile evidence; no new journey claimed. |
| Genuine provider and external intelligence evaluation | BLOCKED | Synthetic RCA equals baseline; category accuracy about 64.5%. |
| Independent AF-A01–A06, AF-H01–H06, GR-F01/R01/R02 acceptance | BLOCKED | Implementer checks are not independent certification. |
| Restricted customer pilot | BLOCKED | Sustained capacity and independent acceptance remain open. |
| Unrestricted production | FAIL qualification | No certified sustained envelope or independent acceptance. |

The next milestone is external customer validation under its own approval and evidence plan. The 1,000 overlapping authoritative workflows, 100 million workflows/day, 1,000+ connectors and 25% cost reduction remain unqualified expansion objectives.
