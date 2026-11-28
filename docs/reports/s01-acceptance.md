# S01 acceptance evidence — 28 November 2026

## Decision and exact scope

**PASS for the documented S01 local development reference**, with no unresolved
critical/important findings identified by the independent agent review.

**Tested source commit:** `730b9fe82e8cc0fa483f8c9f81620481549b02b9`.
**Public base:** `0bc708199657ab91d065edc7ff058562e8e66ea3`.

The independent reviewer used a separate clean checkout and was not the runtime
implementer or the acceptance-test author. The review found three real defects in
an earlier passing revision; each was reproduced, corrected, regression-tested and
rechecked at this source commit. See the [audit](s01-audit.md) for their causes.
This is independent agent engineering review, not human sign-off or a security
certification. Later evidence/documentation commits do not change the tested
runtime, tests, examples, benchmark, CI or packaging files; their Git objects are
listed in the [source manifest](evidence/s01-2026-11-28/source_manifest.txt).

## Verification results

| Check | Actual result |
| --- | --- |
| Author `make verify`, Python 3.12.14 / SQLite 3.53.1 | 104 tests passed; compileall passed |
| Independent `make verify` in Python 3.12.14 `venv --without-pip` | 104 tests passed; compileall passed |
| Independent Python 3.13.5 / SQLite 3.46.1 suite | 104 tests passed |
| Real SIGKILL demo | Child exit `-9`; recovered uncertain; reconciled to succeeded |
| Independent fake-provider ledger in demo | One provider call; one physical effect |
| Replay in demo | Zero adapter calls |
| Offline wheel build/install and installed CLI outside checkout | Succeeded; reported version `0.1.0.dev0` |
| Retained local benchmark | 300/300 measured successes; zero failed, uncertain, unfinished or measurement-error samples |

Python 3.11 and the hosted CI matrix were configured but not locally executed by
this review. Hosted CI status is separate from this record. The retained logs are
the original stdout/stderr of the two Python 3.12 verification runs; other observed
checks are identified honestly in the machine-readable record without fabricated
standalone logs.

- [Machine-readable acceptance record](evidence/s01-2026-11-28/acceptance.json)
- [Author verification log](evidence/s01-2026-11-28/implementation_verify.log)
- [Independent verification log](evidence/s01-2026-11-28/independent_verify.log)
- [Crash demo result](evidence/s01-2026-11-28/demo_result.json)

The suite includes 13 dedicated process-crash/ownership tests plus the real crash
demo, generated historical checkpoint cases, invalid transitions, version/identity
conflicts, transaction failures, context mutation, uncertain cancellation and the
three independent-review regressions. Test counts are not a substitute for the
individual invariant or the stated threat model.

## Reproducible local baseline

The retained run used the clean source SHA above, CPython 3.12.14, SQLite 3.53.1,
Linux x86-64, a local ext4 mount, `journal_mode=DELETE` and `synchronous=EXTRA`.
The physical storage medium and host synchronization implementation were not
established. CPU visibility/affinity was nine logical CPUs; CPU quota information
was unavailable. Hardware, mount, runtime and measurement boundaries are recorded
in the raw metadata rather than inferred from the processor model name.

Workload: **one runner, one in-flight workflow, three trusted pure steps**, three
repetitions of 100 measured runs, ten warmups per repetition, seed 1729. No faults,
model calls, network calls or adaptive policies were injected into this performance
measurement; faults are exercised separately by the acceptance suite.

| Measurement | p50 | p95 | p99 |
| --- | ---: | ---: | ---: |
| Admission plus three-step execution | 18.418 ms | 21.714 ms | 24.296 ms |
| Execution after admission | 15.785 ms | 18.643 ms | 21.169 ms |
| Full-history replay | 0.602 ms | 0.902 ms | 0.995 ms |
| Validated checkpoint-prefix plus suffix replay | 0.723 ms | 1.109 ms | 1.221 ms |

Admission/execution timing excludes opening the DB, warmup, checkpoint creation and
replay. Full validation is included in both replay paths. Prefix validation remains
O(history); checkpoint replay is not an acceleration in this baseline. The raw
record also measures checkpoint creation and admission separately.

The p99 values are descriptive nearest-rank observations, not an SLA. At 300
samples the recorded equal-tail 95% order-statistic interval has no finite upper
bound for p99, and independence/stationarity are not established for sequential
local measurements. Do not extrapolate these results to distributed concurrency,
live LLM latency or cost savings. No executable base existed for a matched
before/after speed comparison.

- [Raw per-run timing samples](evidence/s01-2026-11-28/raw_timings.json)
- [Full benchmark summary and metadata](evidence/s01-2026-11-28/benchmark_summary.json)

Reproduce from this source revision:

```bash
python3 -m venv --without-pip /tmp/agentfabric-verify-env
make verify PYTHON=/tmp/agentfabric-verify-env/bin/python
make demo PYTHON=/tmp/agentfabric-verify-env/bin/python
/tmp/agentfabric-verify-env/bin/python -m benchmarks.local_runtime \
  --output /path/to/new/local-benchmark \
  --repetitions 3 --runs 100 --warmup 10 --seed 1729
```

Choose a new output directory and record its actual filesystem. In this review
environment `/tmp` is memory-backed, while the retained benchmark above used the
ext4 workspace mount. Results from those locations are not interchangeable.

## Remaining work

S02–S08 remain planned: PostgreSQL workers/leases/fencing and backpressure;
authenticated capabilities and provider contracts; sandbox/resource enforcement;
evaluation/verifier and adaptive-policy experiments; overlapping-workflow load
campaigns; service middleware, observability, deployment and release review.

The 1,000-in-flight objective and 25% cost-reduction objective remain targets.
The backend still trusts adapter versions, pure-effect declarations and local
operator reconciliation evidence. There is no production tenant boundary, secret
storage, backup/restore certification or power-loss test result. See the
[operating contract](../public/s01-runtime.md) for the supported scope.
