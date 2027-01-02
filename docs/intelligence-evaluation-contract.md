# Intelligence evaluation contract v2 (next campaign; nothing here has been run)

Purpose: replace the synthetic Lab as the evidence for diagnosis quality with genuine external failure datasets, after the synthetic result
that service localization on the Lab equals a trivial baseline (so shows no advantage) and that telemetry-invisible conditions are 0%.

## Datasets
| Dataset | Use | Facts known locally | Open before use |
|---|---|---|---|
| **RCAEval** (primary) | labeled microservice root causes with metrics, logs, traces | index `cases.parquet`: 735 cases with `root_cause_service`, `fault`, `inject_time`, system; pinned HF revision `8b6c06a7a15bcecdbf70b611a13b789c5925dc17`; **one** case downloaded (`re2ob_checkoutservice_cpu_1`: 392k trace rows, 171k logs, 1,441 metric rows) | licence, per-suite fault taxonomy, remaining downloads (size), checksum manifest |
| Loghub | genuine operational logs | none acquired for this contract | licence, label semantics |
| OpenTelemetry Astronomy Shop | real distributed telemetry, injectable faults | none acquired | local run, fault flags as labels |
| Tau-bench / ToolSandbox / BFCL | stateful tool outcome correctness | none acquired | licences; these test outcome verification, not RCA |
| Ecosystem Lab v2 | regression only (synthetic) | 100,000 episodes | never again the headline number |

Each dataset needs a source manifest (URL, revision, SHA-256, licence, privacy note) committed before any run.

## Separation and adapters
- Labels (root-cause service/fault, injection time, expected outcome) live in a label store the product process cannot read. The adapter
  converts raw telemetry only (traces to OTLP; metrics and logs only once those signals are ingestible, otherwise the case is reported
  as **unsupported signal**, not silently scored on traces alone).
- Time is respected: only evidence from before the diagnosis request time is visible (no peeking at post-fault data unless the
  case definition allows it, stated per run).
- Rules and thresholds are frozen by commit hash before the held-out split is opened. A development split is stated and never reported.

## Cases that must be difficult
Stratify, and report separately: single fault with a visible symptom at the root cause (easy); symptom far from the cause; cascading
failures where the first erroring span is a victim; fault visible only in metrics or logs; two simultaneous faults; no fault (healthy
control); noisy but benign errors; missing or late telemetry; same symptom with different causes (e.g. CPU vs memory vs delay on the
same service).

## Metrics
Root-cause service top-1/top-3/top-5 and average rank; fault-type accuracy; per-stratum values above, with bootstrap 95% intervals
over cases; at least **three independent samples** per claim (distinct seeds or disjoint case subsets). Health-control false-diagnosis rate.
- **Evidence sufficiency:** for each answer, does it cite the spans/metrics/logs that actually discriminate (checked against the label's
  ground-truth signal), and is every cited fact reproducible from stored evidence. Answers citing nothing count as unsupported.
- **Calibrated abstention:** the system may answer, rank with low confidence, or abstain. Report the risk-coverage curve (error rate
  against fraction answered), expected calibration error for any stated confidence, and the abstention rate on cases whose ground truth
  is not visible in the supplied signals. A confident wrong answer is worse than an abstention; strength scores that are not
  calibrated must be labelled as such or removed from the claim.
- Operational cost: latency per diagnosis, and ingestion volume.

## Baselines (fair, frozen before running)
(1) first erroring span's service; (2) service with highest error count; (3) service with the largest latency or metric anomaly (robust
z-score of a selected metric against the pre-fault window); (4) topology-propagated anomaly rank (anomaly score back-propagated along
observed call edges); (5) published open-source RCA methods shipped with RCAEval, where licence and installation permit, run
exactly as documented; (6) AgentFabric with each evidence source disabled in turn (ablation). The baseline set, parameters and
tuning budget are written down first; AgentFabric gets no larger tuning budget than they do.

## Acceptance of the result
Report every dataset, case count, stratum and failure, including unfavourable ones. A claim of advantage requires a better interval-
separated result than the strongest baseline on held-out cases from a genuine dataset, three samples, with evidence sufficiency and
abstention reported. No such claim exists today.
