# INVALID: 429-contaminated intelligence evaluation runs (do not cite)

**Status: INVALID. Excluded from every accuracy metric.** Raw result files are **not recoverable**: the three JSON files of the first
held-out run (seeds 2, 3, 4) were overwritten by the corrected rerun, and I deleted them before that rerun without archiving them.
Recorded here only from console output of the time, so that the failure is not hidden.

Cause: the evaluation deployment used the product's default per-key read limit (`read=600` per minute). About 2,000 read requests were
issued in under a minute, the product correctly answered HTTP 429, and the harness (which then did not check statuses) scored each
unanswered request as an empty prediction, i.e. as a miss.

Evidence that survives (console output of that run, not raw files):
- Printed `root_cause_service` for seeds 2, 3, 4 (n=560 each): top-1 = 0.4661, 0.4607, 0.4625 for AgentFabric **and** for the baseline
  (they are identical because both are the same empty prediction on the unanswered requests).
- A diagnostic rerun of seed 2 counted statuses (investigation, assurance): (200,200)=385, (200,429)=29, (429,429)=549, (429,200)=37, so
  615 of 1,000 investigations and 578 of 1,000 assurance reads were rate-limited.
- Printed assurance precision/recall for that run were not recorded.

Consequence: the 0.46 figure measures the rate limiter, not diagnosis quality. Valid results are only the files
`intelligence_eval_seed{2,3,4}.json` produced after the harness began to raise on any non-200 response and the evaluation deployment's
limits were raised (`read=6000000,...`). A 15-episode-per-scenario development run (seed 1) was used to adjust rules and is not valid
as held-out evidence either.
