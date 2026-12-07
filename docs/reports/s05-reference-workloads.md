# S05 bounded reference workloads

Run `make demo` or retain the six runs with
`python3 -m examples.reference_workloads --work-dir /tmp/s05-fresh`.
Inspect a retained run with
`python3 -m agentfabric replay --db /tmp/s05-fresh/reference.db --namespace s05 --run-id reconcile-review --full`.

All three definitions use two S01 pure steps. The assessment preserves evidence for review even when the decision fails. Synthetic test results identify failed tests. Synthetic log and metric observations must corroborate exactly one service for attribution. Ledger reconciliation compares signed integer totals per account across two sides of a single synthetic currency. Missing sides require review even for a zero total.

Inputs use 1–64 rows, immutable observation IDs, ASCII labels up to 32 characters and amounts bounded to ±1 billion minor units per entry. Identical repeated observations count once. Conflicting IDs and malformed rows raise InvalidEvidence. The demo checks exact assessments and decisions against hand-written expectations, repeats each submission, checks event history, closes the database and compares full and historical-checkpoint replay against the original states.

## Limitations and open integration gates

These examples consume fixed local fixtures. Triage assumes one final result per test. Attribution demonstrates corroboration only and cannot establish causality. Ledger totals can mask offsetting line-item errors. The examples perform no code execution from inputs, network collection, or financial transactions.

This slice covers local synthetic execution only. Independent review of workload semantics, integration against the project's eventual workload contracts, and broader S05 acceptance remain open. Replay after a clean reopen is covered here. The existing S01 crash demo separately exercises interrupted effects.
