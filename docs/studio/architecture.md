# Studio control plane

The journal stays authoritative for governed runs. Studio adds an index, a job queue, independent
verification and evidence handling around it; it never introduces a second execution state machine.

```
browser ─► Studio server (proxy, session auth) ─► API (/v1, FastAPI) ─► control-plane SQLite
                                                          ▲                    │ jobs
                                          SDK ingest ─────┘                    ▼
                                                                       worker process(es)
                                                                     governed runtime / reference
                                                                     executor ─► journals + provider
                                                                                  ledgers (per run)
```

* **Identity & isolation** — API keys (`viewer`, `operator`, `ingest`) hash-stored, workspace scoped; a foreign
  id is a 404. Every privileged action is written to an append-only audit log without secrets.
* **Durable jobs** — idempotent admission (`Idempotency-Key`), fenced leases (epoch), bounded retries,
  expired leases requeued; completion writes are rejected from a superseded worker.
* **Native scenarios** — duplicate refund, unknown outcome, unauthorized CRM write, worker crash. Executed for real
  against isolated synthetic providers; a child process is `SIGKILL`ed at the fault point.
* **Baseline vs candidate** — the baseline is a reference blind-retry executor, the candidate is the AgentFabric
  runtime; both run the same adapters. Revisions are registered and hash-bound (`policy_hash`).
* **Verification** — computed from the providers' own ledgers, never from executor claims. Four separate facts:
  execution status, safety verdict, task verification, evidence provenance. Missing evidence is never a pass.
* **Evidence** — digest-sealed and re-verified on every read against the journal hash chain and provider ledgers.
* **Release verdict** — derived on read, bound to baseline revision, candidate revision, suite and fixture
  version. Outcomes: `blocked`, `needs_evidence`, `eligible_for_human_review`. Never a production approval.
* **Observed external agents** — authenticated, idempotent, secret-redacting, hash-chained ingestion. Recorded as
  `observed_external`; not replayable or controllable.

Out of scope (reported by `/v1/runtime/capabilities`): job cancellation, manual reconciliation, approvals,
distributed PostgreSQL execution, SSE.
