# Scale qualification

**State: BLOCKED beyond reference-driver validation.** The 100 → 1K → 10K → 100K → 1M → 10M → 100M episode progression has not been run with the corrected driver. Earlier 10K files remain preserved as compatibility evidence, not a sustainable-throughput claim. The local reference run is 100 synthetic one-span requests, not workflow execution.

The 100 million workflows/day objective implies about 1,157 workflows/s average and 5,787 workflows/s at a fivefold peak; at 20 spans/workflow that is about 23,148 spans/s average and 115,741 spans/s peak. These are planning arithmetic, not measured capacity. Retained span volume, outstanding workflows, active execution, 1,000 overlapping workflow support and 25% cost-per-verified-success remain unqualified. M6 should use bounded rate sweeps, streaming datasets, correctness gates and explicit host resource budgets before advancing stage size.
