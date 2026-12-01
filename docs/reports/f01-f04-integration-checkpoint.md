# Studio integration checkpoint

Frontend reviewed revision: `77427441d70c9b71341008d6849a3c41e1ec24be` (GitHub main). Backend base: `c4358bf4fd94d63686b4450bde67589f74c4ffc8` (S07 preview). This is a partial self-review, not independent acceptance.

## Findings

- Backend main `0bc708199657ab91d065edc7ff058562e8e66ea3` has documentation only; the S01 PR is open. The named S02 distributed-runtime branch points at the S01 SHA `cd22eaa6f5375e8454cf485668410a16c3b545f0`. Other S02 review branches have distinct code. The S03-S07 branches are previews; neither their names nor test counts establish readiness. S08 was not found in the enumerated remote branches.
- S07 adds a one-shot local operator protocol around the S01 store, read-only and lock-aware. Inspect uses checkpoint replay and replay rebuilds the full journal. Its result contains status, sequence, aggregate step-status counts and cancellation; it does not contain individual step details, run discovery, workflow submission, production authentication or external receipts. The bridge does not add these capabilities.
- Studio contains five primary destinations and an in-browser synthetic adapter. Its S07 snapshots are manually imported and unverified. The Context module has an HMR identity-preservation mechanism; the prior failure and correction have not been independently reproduced in a running browser. Local persisted-run validation is shallow and warrants adversarial testing. The frontend has not been fully audited or changed.
- The demo's provider is a separate local SQLite fake; it is not an external connector. Native demo observed a single provider call and effect after SIGKILL recovery and zero adapter calls on replay.

## HTTP bridge boundary

Version 1 exposes GET `/v1/runs/{namespace}/{run_id}/{inspect|replay}`. The database is selected by the operator at startup, never by a request. Authorization is a pre-shared bearer token provided through `AGENTFABRIC_GATEWAY_TOKEN`. It listens only on loopback, rejects Origin requests and unrecognized Host headers, and has no CORS. Use only behind a trusted same-origin proxy that injects authorization and restricts access; no such proxy or user authentication is provided here. The bridge is a local preview, not a public deployment or multi-tenant security boundary. It uses a single-threaded server; concurrent requests can queue and an idle client can delay service. Do not expose it to untrusted traffic. Never embed the gateway token in browser code.

The bridge delegates to `OperatorClient` and retains its deadline and exclusive ownership checks. Operator errors are surfaced explicitly; there is no synthetic fallback. Paths and payloads are not logged. It does not launch workflows, export independent receipts or deliver frontend integration.

## Verification and remaining work

`python3 -m examples.durable_demo --work-dir /tmp/agentfabric-f01-demo` observed succeeded result 17, replay adapter calls 0, provider calls 1, effects 1. `python3 -m unittest tests.test_http_gateway` covers auth, invalid paths, origin, explicit errors, real native inspect/replay and busy lock handling. Full test suite results are to be reported from the execution session.

Still required: full frontend and backend branch audits; HMR reproduction and browser/responsive tests; typed asynchronous adapter and secure same-origin server integration; individual step evidence contract; real UI verification and evidence export; independent review; connector, isolation, performance, adversarial and deployment milestones. This document does not claim the first end-to-end Studio milestone is complete.
