# Scaling and economics boundary

The historical 100K/40 physically durable run at backend `3ead4b1` was **unsuccessful**: 72 offers were unsent, eight requests timed out with uncertain outcomes, and 453,144 acknowledged spans were readback-verified. The final corrective runtime `966d598` adds a PostgreSQL checkout ping and has no sustained performance measurement. These figures are descriptive resource ratios from a failed run, not a capacity or cost guarantee.

| Historical observation | Computation | Limit |
| --- | ---: | --- |
| Database growth per acknowledged span | 967,835,648 / 453,144 ≈ 2,136 bytes | Includes this schema/index mix and retained history only. |
| WAL bytes per acknowledged span | 1,806,452,500 / 453,144 ≈ 3,987 bytes | Host PostgreSQL counter under this run; checkpoint and reuse effects vary. |
| API CPU per acknowledged span | 450.63 / 453,144 ≈ 0.000994 CPU seconds | Excludes database, driver, connector, projection and verification CPU. |
| Failed-run verified acknowledged goodput | 181.258 spans/s | Not completed workflows/s or sustainable capacity. |

The founder's planning workload of 100 million workflows/day at 20 spans/workflow is 2 billion spans/day, about 1,157 workflows/s and 23,148 spans/s average. A fivefold peak is about 115,741 spans/s. Applying the small-run storage ratios *only as a stress illustration* yields about 4.27 TB database growth and 7.97 TB WAL/day before replicas, backups, connector evidence, queries or retention. This arithmetic is not a production forecast: partitioning, payload distribution, indexes, compression, failure rates and architecture could change every ratio. The observed failed 181 spans/s is orders of magnitude below the planning rate, and no multi-replica scaling evidence exists.

The reproducible cost model for an external pilot is:

`cost per million verified observations = (compute + physical storage + WAL/backup + network + operators + unsuccessful-attempt costs) / verified observations × 1,000,000`.

`cost per verified successful task = all workload costs, including failed and uncertain attempts / independently verified successful tasks`.

No provider price schedule, deployment region, retention period, replica count, customer workload, independently verified task denominator or equivalent-quality competitor bill has been fixed. Accordingly, dollar cost, 25% savings and a credible hyperscale hardware plan are **BLOCKED**. Obtain a clean sustained capacity boundary, current provider quotes and paired external tasks before using this model for a purchase or pricing decision.
