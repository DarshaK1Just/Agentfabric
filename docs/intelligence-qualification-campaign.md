# Intelligence qualification campaign (synthetic dev and test executed)

# The finite V1 campaign ran this frozen tenant-disjoint synthetic development and held-out protocol; exact sealed results and limitations are in `docs/product-convergence/FINAL_V1_QUALIFICATION.md`. A genuine RCAEval traces-subset campaign remains blocked because the local download is incomplete.

The previous numbers (100% root-cause service equal to a trivial baseline,
about 64.5% category accuracy, 0% telemetry-invisible detection, mismatch precision/recall 1.0 only with a bound read-back) are synthetic
Lab results and are not evidence of superiority. The 429-contaminated first run stays INVALID (`benchmarks/results/INVALID_429_contaminated.md`).

## 1. Revision binding and append-only evidence
- A run begins by writing a **sealed manifest** (`intelligence_eval_<UTC>_<runid>_manifest.json`) before any episode is processed: backend
  commit, working-tree-dirty flag, schema version, harness SHA-256, SHA-256 of every input file, the SHA-256 of the pre-registered
  category map, Python and platform, seeds, split. A dirty tree is refused unless `--allow-dirty`, and such a run is marked not claim-eligible.
- Raw results are written **exclusive-create** (`open(path, "x")`) under unique names that contain the run id; an existing file can never be
  replaced or edited. A rerun is a new run id. Every file's SHA-256 is appended to `benchmarks/results/SHA256SUMS.log`.
- A bad run is never deleted or edited: it gets a sidecar `INVALID_<runid>.md` stating the cause, and is excluded from metrics by that sidecar.
- Opening the **test** split is itself recorded in `TEST_SPLIT_OPENED.log` and is only possible with `--freeze-commit` equal to the current
  commit, i.e. after rules and thresholds were committed.

## 2. Splits (disjoint)
Episodes are split by **tenant** (`sha256(tenant) mod 10`): development buckets 0-1, validation 2-3, test 4-9. No tenant appears in two
splits, so near-duplicate episodes cannot leak. Rules and thresholds may be changed only against `dev`; `validation` is for choosing between
frozen alternatives and fitting any calibration; `test` is opened once per frozen commit. For RCAEval the same discipline applies with groups
of (system, fault, injected service) so repetitions of one injection stay in one split.

## 3. Datasets
| Dataset | Status | Role |
|---|---|---|
| Ecosystem Lab v2 (synthetic) | available locally, 100,000 episodes | regression and mechanism checks only; never the headline |
| **RCAEval** | licence **MIT** per the dataset card, not gated, current revision `8b6c06a7a15bcecdbf70b611a13b789c5925dc17` (the one already pinned), 2,080 files; 735 cases indexed, **one case downloaded** | primary genuine root-cause set. The licences of the benchmark systems it records (Online Boutique, Sock Shop, Train Ticket) were not checked here |
| Loghub, OpenTelemetry Astronomy Shop, Tau-bench, ToolSandbox, BFCL | not acquired | later; each needs a manifest (URL, revision, SHA-256, licence, privacy note) first |

**Signal support limit.** The product ingests traces only. RCAEval cases are mostly metric- and log-driven; cases whose root cause is
visible only in metrics or logs are reported as **unsupported signal**, never scored as if traces sufficed. Logs and metrics ingestion is not
implemented, so the first RCAEval campaign is a traces-subset campaign and must say so.

## 4. Difficult causal strata (reported separately)
Visible symptom at the root cause; symptom far from the cause; cascades where the first error is a victim; fault visible only in metrics or
logs; two simultaneous faults; healthy controls; benign noisy errors; missing or late telemetry; identical symptoms from different causes.

## 5. Baselines (fixed before running)
B1 first error span's service; B2 service with the most error spans; B3 service of the slowest non-root span; B4 root service (all in the
harness); then topology-propagated anomaly rank, and the published RCA methods shipped with RCAEval run exactly as documented where licence and
installation allow. Ablations of AgentFabric with each evidence source off. Every method gets the same tuning budget on `dev`.

## 6. Measures
Primary (pre-registered): root-cause service top-1 on the RCAEval test split, with a case-level bootstrap 95% interval. Secondary: top-3,
fault-type accuracy, per-stratum values, healthy-control false-diagnosis rate, mismatch precision/recall with the provider's state held
out from the product, abstention coverage. **Evidence sufficiency:** an answer is sufficient only if (S1) every cited span, metric or log line
exists in stored evidence and is recomputable, (S2) the cited evidence contains an observation that distinguishes the top hypothesis from each
listed alternative, (S3) no claim is uncited; report "correct and sufficient" separately from "correct but insufficient". **Calibrated
abstention:** the product currently emits rule scores, not probabilities, so no ECE can honestly be reported; the harness reports empirical
selective accuracy by score threshold (risk-coverage) and states that calibration is absent. A calibrated confidence, fitted on `validation`
only, is a prerequisite for any calibration claim.

## 7. Statistics and reporting
At least three independent samples per claim (distinct seeds or disjoint folds); cases, not spans, are the resampling unit; unfavourable
results are published with the same prominence; no claim of advantage unless the primary metric beats the strongest baseline with
non-overlapping intervals on the test split. No commercial or market claim.

## 8. Execution (completed for synthetic dev and test after host release)
Development used `--split dev --seeds 1,2,3`; after a benign L2 connector-harness correction and freeze commit `1e10fe8f23527b9a80df17083799f32f360657dd`, the test run used `--split test --seeds 1,2,3 --freeze-commit 1e10fe8f23527b9a80df17083799f32f360657dd`. The failed setup, non-claim recheck and successful runs are preserved in the checksummed external raw archive. The algorithm was not tuned against held-out answers. Existing accepted PR CI supplied the earlier full regression results; the harness correction received a focused manifest-contract test, not a new full regression matrix.
