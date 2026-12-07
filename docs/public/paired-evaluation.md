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

## Version 2 runtime-backed comparison

From a Linux checkout with Python 3.11+ run the following commands. Choose a fresh work directory for each comparison. Its parent must exist.

```sh
python3 -m examples.runtime_evaluation --work-dir trial-17 --seed 17 > trace-v2.json
python3 -m agentfabric replay --db trial-17/candidate.db --namespace s04 --run-id zero --full
```

The trace pins the entire v1 fixture including development cases by SHA-256 over canonical JSON after sorting cases by ID. Each role records a content-derived policy version ID over the normalized S01 definition and the source text of its sole trusted pure handler. Source-only edits may change the ID. The ID identifies this policy artifact within the checkout. Reproduction also requires the recorded checkout revision and a compatible Python/S01 runtime.

The two workflows receive identical admissions containing only the operand pair and case seed. Each role owns its own database. For each case the evaluator closes the admitting runtime, opens another to execute the pending workflow, then reopens without handlers and compares full replay with terminal state. Raw rows identify the journal by role and case ID, retain the admitted input hash and record actual output, error category and status. Fresh-directory enforcement preserves earlier trials. Infrastructure errors abort the comparison and can leave partial journals in the reserved directory.

The forward workflow computes floor division in fixture order. The deliberately regressed candidate reverses the operands. Hand-authored answers give one agreement, one wrong result and one candidate execution failure. All three pairs count toward the correctness difference. Each role consumes three deterministic usage units, one per durable pure-step start, including the failed division. Monetary cost is unmeasured. These units do not estimate dollars, tokens or runtime.

This increment covers one built-in pure workflow family, graceful restart after admission and adapter-free full replay. External data provenance, broader policy and provider adapters, billing, population-level uncertainty, promotion criteria, authorization and rollback evidence remain open.

## Explicit local activation and rollback

The gate stores a single local SQLite pointer for a predeclared pair of built-in policies. Initialize it with a private trial path, operator-chosen fixture, seed and role order before collecting the trace. Initialization pins the complete fixture, both policy content IDs, and these fixed thresholds: at least one additional correct case, zero baseline-correct regressions, zero execution failures in either role, and at most 16 journaled starts per role. Held-out inputs from the published runtime demo are ineligible.

Run this disposable positive control from the checkout root:

```sh
trial=$(mktemp -d)
export trial
cat > "$trial/fixture.json" <<'JSON'
{"schema_version":1,"cases":[{"id":"q","split":"heldout","input":[9,3],"expected":3},{"id":"same","split":"heldout","input":[2,2],"expected":1}]}
JSON
python3 -m agentfabric.policy_gate init --db "$trial/gate.db" --local-intent --fixture "$trial/fixture.json" --baseline reverse --candidate forward --seed 17
python3 - <<'PY'
import json, os
from pathlib import Path
from agentfabric.runtime_evaluation import evaluate_runtime
root = Path(os.environ["trial"])
fixture = json.loads((root / "fixture.json").read_text())
report = evaluate_runtime(fixture, baseline="reverse", candidate="forward", seed=17, directory=root / "run")
(root / "trace.json").write_text(json.dumps(report))
PY
python3 -m agentfabric.policy_gate activate --db "$trial/gate.db" --local-intent --revision 0 --trace "$trial/trace.json"
python3 -m agentfabric.policy_gate rollback --db "$trial/gate.db" --local-intent --revision 1
python3 -m agentfabric.policy_gate show --db "$trial/gate.db"
```

Activation reruns the enrolled fixture with the built-in policies in fresh temporary local journals and requires the entire canonical v2 trace to match. A single SQLite write transaction checks revision and current policy, then commits the pointer, revision and evidence digest together. Rollback restores the enrolled baseline and retains the last activation evidence digest. Use show after an interrupted command to discover the committed revision. An interrupted initialization can reserve an empty database path; choose a fresh path for a new enrollment.

Keep the database, fixtures, evidence and checkout under trusted local ownership. The digest identifies content and the explicit intent flag requests a local mutation. Neither provides operator authentication. This pointer controls only this local experiment. The positive control exercises the transaction and thresholds. Representative held-out workloads, model/provider identity and actual cost evidence, deployment authorization, runtime routing and operational rollback validation remain open.
