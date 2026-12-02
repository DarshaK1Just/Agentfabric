# Go execution integration

The optional `AGENTFABRIC_RUNNER=go` worker path consumes the existing authoritative
execution APIs. Python owns claims, DB-clock lease renewal, policy, attempts,
deadlines, publication and release decisions. No Go database access or scheduler
is introduced. The Python transport is vendored from this project's Runner
source59d6756 under `studio/_go`; it is not a dependency on an unrelated `adapter`
package. The master execution secret is held only by the trusted API/worker.

Configure `AGENTFABRIC_GO_RUNNERS` as a secret JSON mapping workspace IDs to:
`socket`, externally pinned `incarnation`, immutable image digest `image`,
`control_url`, workspace-scoped unprivileged `operator_key`, `policy_id`, optional
`environment` (default staging), `deadline_seconds` (default600, at most3600 for
this runner). Do not use a privileged proxy key. The policy must explicitly allow
`execute_harness` for `go_runner` and its digest-bound workload arguments.
No allow policy, token, runner or incarnation is generated on behalf of an agent.
Initial operator provisioning belongs to the trusted host administrator.

The existing LeaseKeeper remains active. Worker admission binds claim/incarnation
and one immutable deadline; dispatch begins with single-use policy authorization
before any Go request. The attempt produces a stable execution ID. The bridge
checks authoritative state while polling, cancels on ownership loss, completes the
original attempt and appends runner-reported facts. Missing/lost/uncertain replies
never select Python fallback or authorize a new execution. An expired deadline
is never extended to finish evidence publication. Go supports deadlines at most
one hour; longer/unbounded pre-existing job deadlines are refused.

Evidence is automatically bundled using `artifacts.pack`, announced, uploaded and
registered through the authoritative API. Replaying a completed intent reads the
existing Go receipt; it does not submit again. Repeating publication reconstructs
the same bundle from that receipt. Lost acknowledgements can be reconciled with
the same IDs. Failed/late publication is explicit, not business success. A
reproduction whose publication/authority fails records an inconclusive failure
where the claim still permits a fenced write. Lost claims retain unresolved state.

`GET /v1/artifacts/{id}/content` is reader-authorized and workspace-scoped. It
re-reads/hashes stored bytes before serving a download. Registered artifacts are
`runner_published`, integrity verified, business outcome unverified. They do not
replace independent provider verification. The browser has read-only artifact
routes; execution, artifact publication, approvals and secret writes stay denied.

Tests `test_go_bridge` execute a real API process, Unix Go supervisor and Docker;
`test_go_customer_workflow` preserves the existing full customer assertions, uses
HTTP plus a real worker process and independent synthetic payments service, checks
automatic artifact registration, and runs on SQLite/PostgreSQL. The original
Python sandbox remains separate and unchanged; test-only Docker namespaces keep
its reaper away from unrelated shared-daemon containers. This is not a genuinely
isolated daemon or matched performance comparison.

Rollback: stop new admission, drain/cancel and reconcile every ambiguous original
execution/attempt. Preserve Go's entire ledger, incarnation pin and Python intent
history. Select the Python path only for genuinely new work after reconciliation.
No schema down-migration is added; use the existing encrypted backup/restore
procedure when rolling back to older backend schemas. Never reset Go identities,
create a new operation ID, or bypass policy to force progress.

The separately packaged external-binary gate is documented in `integration/go_runner_tests/README.md`. Backend-only CI is not cross-repository Go acceptance.

The external contract campaign also revokes cancellation/lease/deadline authority
only after Docker reports the workload running. It verifies cancellation of the
original execution identity, zero successful artifact publications and retained
uncertainty rather than redispatch. This healthy-daemon test does not establish
stalled real-daemon behavior or independent Codex 2 acceptance.
