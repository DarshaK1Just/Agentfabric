# Independent-acceptance findings AF-A01 to AF-A06 — what changed, what is NOT yet confirmed

The independent QA package (`FINDINGS.md`, original reproducers) was not available to the implementer. Each item below was
corrected from its one-line description, with regression tests written by the implementer on SQLite and PostgreSQL. **None of
these is declared fixed until the independent reviewer reruns the original reproducers on the corrected revision.**

| ID | Behaviour before | Behaviour now | Tests |
|---|---|---|---|
| A01 | `chain_ok` recomputed event hashes from a stored `payload_hash` column; payload text, timestamps, redaction/lateness and the execution's agent/revision were not committed | Version-2 commitments: payload hash recomputed from the stored canonical payload; event hash covers time, redaction, lateness; chain genesis commits the execution identity; sequence, count, head, status and start-time projections validated. Version-1 rows are reported `legacy_commitment` and are never trusted | `test_telemetry_integrity.py` |
| A02 | evidence digest covered contract digest, bundle and provider reads only: verdict, assertions and identities could change undetected | `agentfabric.evaluation/2` digest over the complete result, verdict, contract/execution identities (incl. chain head) and provider evidence; release reports reference exact evaluation digests and are invalid if one changed. Version-1 evaluations are never intact | `test_assurance_corrections.py::EvaluationDigestTests` |
| A03 | one deployment-wide provider key served every workspace | per-workspace encrypted credential; the deployment key is not a fallback (opt-in flag, refused in production). **Not done:** object-authority binding of provider objects to the request, environment-scoped credentials beyond test mode | `ScopedProviderCredentialTests`, `WorkspaceCredentialIsolationTests` |
| A04 | a requested baseline with too little evidence produced a note and could PASS | explicit baseline without usable evidence => `insufficient_evidence` | `RequestedBaselineTests` |
| A05 | a contract with no mandatory assertion evaluated to `pass` and could be pinned in a suite | evaluation marked `informational`; suites reject such contracts; existing suites pinning one yield `insufficient_evidence` | `InformationalContractTests` |
| A06 | a retry with the same event id but different time/agent/revision could be accepted as a duplicate | exact retry = duplicate; any differing immutable field = 409; the server's `late` marker cannot be supplied by a client | `RetryAndConflictTests` |
