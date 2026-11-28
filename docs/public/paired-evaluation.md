# Run an offline paired evaluation

From the checkout root, use Python 3.11+ and its standard library.

```sh
python3 -m examples.paired_evaluation --seed 17 > trace.json
python3 -m unittest tests.test_paired_evaluation -v
```

The example runs two sign classifiers on three synthetic held-out inputs. Inspect the minus case in trace.json. Its expected sign is −1 and the candidate returns 0. The baseline scores 3/3, the candidate 2/3 and the candidate-minus-baseline difference is −1 correct case. Each role makes three local function calls. A completed comparison exits successfully even when the candidate loses.

## Version 1 contract

Pass a JSON-compatible fixture to `agentfabric.paired_evaluation.evaluate(fixture, baseline, candidate, seed=17)`. The example module contains a complete fixture. Its exact fields are schema_version (integer 1) and cases (list). Each case requires a unique identifier, named id, a split of development or heldout, an input and a non-null expected outcome. The runtime's canonical JSON validation bounds the fixture to 1 MiB and 64 nesting levels. Duplicate canonical inputs anywhere in the manifest fail validation, including renamed development cases. At least one held-out case is required.

Supply trusted deterministic callables accepting a detached input and an integer seed. Only held-out inputs are executed, in case ID order. The shared per-case seed is the first 52 bits of SHA-256 over the canonical JSON array containing the run seed and case ID. The scorer retains both raw outcomes and uses exact canonical JSON equality, including numeric type. A missing return, invalid JSON value or exception aborts the comparison.

The version 1 trace contains the run seed, ordered case evidence and paired counts. Each row preserves the id, input, expected outcome, case seed and each role's actual outcome and correctness. The tiny, deliberately chosen fixture supports descriptive counts only. Repeating it with different seeds adds no independent cases.

## Remaining work

Real policy and runtime trace adapters, representative independently held-out datasets, provenance for policy training and fixture selection, semantic leakage checks, cost accounting and an uncertainty analysis appropriate to the sampling design remain open. The split check detects exact input reuse within the supplied manifest. Callers are responsible for policy purity and external data provenance. Any promotion requires separately defined acceptance criteria and independent review. This synthetic example establishes runner behavior only.
