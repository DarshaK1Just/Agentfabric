# Benchmark and evaluation protocol

**Status:** Experimental design for the full platform. This branch also provides a reproducible local synthetic benchmark; see the [backend audit](../reports/s01-audit.md) for its bounded evidence. The distributed scale and cost objectives below remain targets.

[Back to README](../../README.md)

## Research hypotheses

| ID | Hypothesis | Acceptance objective |
| --- | --- | --- |
| H1 | Transactional state and fenced workers can recover overlapping workflows without violating defined invariants. | Evaluate at least 1,000 in-flight simulated workflows; no observed stale commits or duplicate physical effects within the stated fault suite and provider model. |
| H2 | Constrained adaptive execution can improve resource efficiency without materially degrading held-out success. | Evaluate a 25% reduction in cost per verified successful task against a fixed-policy baseline with a pre-registered quality criterion. |
| H3 | Validated checkpoint replay preserves state equivalence while reducing work on long histories. | Full replay and checkpoint-plus-suffix replay agree on all defined legal cases; measure latency, storage and validation overhead. |

Thresholds are engineering objectives, not extrapolated results from other platforms. Negative outcomes remain reportable.

## Reliability and concurrency

Exercise legal and illegal transitions, canonical input identity, definition conflicts, duplicate requests, corrupted checkpoint prefixes, missing outcomes, uncertain effects and process interruption. Inject failures before and after persistence boundaries. For S02, introduce competing processes, lease expiry, delayed completion, database disconnects and retry storms.

Use a fake provider with its own durable effect ledger so physical effect counts are independent of the runtime's internal report. Distinguish successful, failed, cancelled, uncertain and unfinished runs. Fail-closed uncertain runs are not counted as successes.

The 1,000-workflow objective refers to simultaneously outstanding/in-flight simulated workflows, not 1,000 worker processes or simultaneous real LLM requests. Record maximum and time-weighted in-flight counts, arrivals, queue depth, worker count and service rate. Include no-fault controls and declared fault schedules. Check final state and provider ledger consistency after every run.

## Performance matrix

| Experiment | Measurements |
| --- | --- |
| Local deterministic workflows | Workflows/s, events/s, execution p50/p95/p99, CPU and RSS |
| History length sweep | Append and replay latency, checkpoint validation overhead, database growth |
| Multi-worker contention | Queue delay, saturation, throughput, lease renewal, stale-write rejects |
| Crash recovery | Time from failure injection to safe recovery or explicit resolution, recovery success rate |
| Resource saturation | Queue depth, connection count, memory, CPU, storage, timeouts and overload behavior |
| Model/tool execution | Provider and tool latency, token counts, cost and verified outcome; separate from offline measurements |

Pin hardware, operating system, dependency lock, storage and durability settings. Use warm-up plus repeated measured trials. Report sample count, raw observations and uncertainty; interpret tail latency cautiously for small samples. Do not confuse healthy checkpoint loading with full process restart or lease-recovery time. Compare matched workloads and durability guarantees.

## Adaptive policy evaluation

1. Version the task environments and split development from held-out evaluation before tuning.
2. Define a fixed-policy baseline using the same runtime, models, tools, environment versions, budgets and pricing schedule.
3. Define candidate policies, their allowed decision variables and hard constraints. Start with interpretable policies; evaluate learned or RL-based alternatives only where reward validity and data support them.
4. Run paired tasks with repeated trials and declared seeds. Capture execution trace, final environment state and verifier outcome, not just a textual assertion of success.
5. Pre-register success criteria, the acceptable quality non-inferiority margin, sample size and statistical method. Report paired differences and confidence intervals.
6. Measure resource efficiency, regressions and failure attribution. Promote a candidate only if quality, safety and reliability gates also pass.

**Cost per success** = total attributable cost of all attempted trials, including failed attempts, divided by the number of verifier-confirmed successes. Report zero-success groups as undefined cost per success, with their total cost and failure count. For local/offline experiments, report tokens or measured compute separately rather than assigning unsupported monetary costs.

## Minimum experiment record

Every released report must include:

- Tested commit SHA and dirty-state status; exact commands and environment lock digest.
- CPU, RAM, GPU if relevant, OS, runtime versions, storage and durability settings.
- Task/environment and verifier versions, provider/model versions, policy config, seeds and workload shape.
- Worker count, arrival pattern, in-flight count, warm-up, sample count, repetitions and injected fault schedule.
- Raw outcomes, timing samples, resource measurements, cost accounting, errors and invariant violation counts.
- Baseline definition, statistical comparison, known limitations and independent reviewer verdict.

An independently reproduced report tied to a public commit is required before any numerical achievement replaces a README target.
