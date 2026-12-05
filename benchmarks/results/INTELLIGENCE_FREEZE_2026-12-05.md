# V1 intelligence evaluation freeze

The algorithm and thresholds in the accepted integrated backend were not changed during this release qualification. The only harness correction before this freeze was a benign metadata pull needed to satisfy the connector L2-before-L3 contract; it provides no oracle outcome state to the product.

- Development run: `intelligence_eval_20261205T045149Z_d694190efa9b`, synthetic Ecosystem Lab V2, tenant-disjoint `dev` split, seeds 1, 2, 3, 40 episodes per scenario.
- Harness SHA-256: `b8414d7fccb05b8ea2f5b7593c560506e4bc1c4cd60959ee8b0b95f7d859902a`.
- Pre-registered category map, baselines, metrics and split are in `docs/intelligence-qualification-campaign.md`; no tuning was performed after reviewing development results.
- Held-out plan: the same harness and algorithm, tenant-disjoint `test` split, seeds 1, 2, 3, 40 episodes per scenario. Report all baseline and failure results. A genuine RCAEval traces subset is not locally complete, so any completed test result is synthetic-only.
- Initial setup failure and the non-claim small recheck remain in the external raw evidence alongside the development run. `SHA256SUMS.log` is append-only.
