# Six defects, reproduced first, then corrected

Each hypothesis was reproduced as a defect on candidate `0b5244c` BEFORE any change (observations below are the raw printed
output of the temporary reproduction tests, kept at the time in `/tmp`). The permanent tests are in
`studio_tests/test_hypotheses.py` and run on SQLite and PostgreSQL.

| ID | Before (0b5244c, observed) | After |
|---|---|---|
| H01 authorization binding | `H01 cross-job/provider accepted: dispatch` — an authorization requested for job 1 (and no provider) dispatched for job B against another provider | authorization must name its job (`execution_ref`) and provider; mismatch/unbound => `authorization_mismatch` / `authorization_not_bound`; policy digest, rule and requester recorded per attempt; double redemption under concurrency admits exactly one |
| H02 reconciliation | `H02 not_applied accepted with in-flight request: not_applied`; `H02 provider effects: 2` (a duplicate) | `not_applied` needs the dispatching attempt's lease gone AND a quiescence window (`AGENTFABRIC_DISPATCH_QUIESCENCE_SECONDS`, default 300) AND no contradicting provider record; absence from a provider that cannot conclude it is `operator_attested`, never `provider_verified` |
| H03 attempt identity | `H03 late completion changed status to: succeeded attempts 2` | immutable `attempt_id` per attempt, history kept; a late report from an earlier attempt never settles a later one (marks `uncertain` / `review_required`) |
| H04 transitive release integrity | `valid_for_release= True` after telemetry corruption and after changing the contract definition | `GET /v1/release-checks/{id}` re-verifies suite, contract digests, every evaluation digest, and each execution's telemetry chain, head and size; row vs committed report must agree; malformed evidence fails closed; reading never re-runs a check |
| H05 reproduction output | harness output could be read as an outcome without separating who vouches for it | `evidence_basis`: harness-reported vs host-observed vs independent witness (always none); `verified_business_outcome: false`; release assurance never reads reproduction results |
| H06 quotas | `H06 created 20 of limit 5` (check-then-insert race) | resource quotas are atomic per workspace and resource (advisory lock; process lock on SQLite): 5 of 5 under 20 concurrent creators, on both engines |

## The 12-14 admissions against a 12/minute budget (H06)
The limiter is a token bucket: capacity 12, refill 0.2/s. A 60-request burst that took a few seconds earned 1-2 more tokens, so 12-14
is the expected bound `capacity + rate x elapsed`, not an overshoot. `test_a_burst_never_exceeds_capacity_plus_the_refill_earned_during_it`
asserts that bound with six concurrent clients on the database clock; `test_there_is_no_fixed_window...` shows a window boundary
cannot double the burst. Rate limits are APPROXIMATE throttling. Resource quotas are STRICT. Financial/amount quotas
are NOT implemented (they need provider-specific amount semantics) and nothing here claims otherwise.

## Cross-tenant ledger, as reported by the independent acceptance (cross-tenant ledger)
Cause: ledgers were deployment-global. Now a ledger is readable only by workspaces named in `AGENTFABRIC_LEDGERS=name=path@workspace[+workspace]`;
a workspace without a grant sees the provider as not configured (same answer as an unconfigured provider). **Configuration
compatibility:** the independent kit must add the `@<workspace>` grant to its ledger configuration; its assertions are unchanged.
Stripe: a test-mode credential never accepts a live-mode object; the credential identity is recorded in the evidence digest; provider
objects can be bound to the request with `authority` bindings, and suites require them for Stripe objects unless
`require_object_authority` is explicitly false.


## Final source-level review (against f1a893f)
Reproduced BEFORE the fix (raw observations): `H1 B register: 422 artifact_corrupt` then `H1 object still in store (A's artifact): False` (a
rejection for a wrong MANIFEST deleted the content-addressed object another execution had registered); `H3 job2 token completes job1's
attempt: 200 succeeded`. Confirmed by reading the source: the Stripe `account_id` was operator-supplied metadata never checked with the provider;
`admit` without `deadline_seconds` left the deadline NULL (no bound); facts/artifact views carried no provenance. All five corrected; tests in
`studio_tests/test_review_corrections.py` (+ account-identity controls in `test_hypotheses.py`) on SQLite and PostgreSQL.
