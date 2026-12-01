# S04 paired evaluation

1. Specify validation, split isolation, deterministic pairing and scoring in tests/test_paired_evaluation.py. Run the focused suite before implementation.
2. Implement agentfabric/paired_evaluation.py using the existing canonical JSON codec. Give each policy a private input and the same per-case seed. Return a versioned JSON trace with exact-match evidence.
3. Exercise a synthetic negative control through examples/paired_evaluation.py. Document replay commands and limitations in docs/public/paired-evaluation.md.
4. Run focused tests, make verify and make demo. Export the reviewed commit range and evidence locally.

## Runtime-backed increment

Add a separate v2 evaluator in agentfabric/runtime_evaluation.py, a local integer-division negative control in examples/runtime_evaluation.py, and focused process/replay tests in tests/test_runtime_evaluation.py. First verify the tests fail for the absent module. Pin the normalized fixture and policy contents, run each role in its own fresh S01 database, score committed outcomes and count durable pure starts. Verify the original suite and both demos before exporting.
