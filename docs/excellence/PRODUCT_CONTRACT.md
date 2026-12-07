# AgentFabric product contract for validation

**Customer promise to test:** Keep the customer's existing AI stack. Connect a *supported* source, understand observed behavior, identify a problem, resolve missing evidence through authorized read-only verification, validate a correction, and measure reliability, performance and cost. This contract is bounded by the exact implementation and capability matrix in `docs/product-convergence/CAPABILITIES.md`; it does not assert universal integration or a production operating envelope.

| State | Meaning | Authority it does not grant |
| --- | --- | --- |
| Observed behavior | Native OTLP spans or durable connector observations from a named source, with relationships and provenance. | Business success, causal diagnosis or authorization to call the provider. |
| Evidence completeness | Whether required trace, incident, provider and outcome facts are present for a question. | Integrity or truth of a present fact. |
| Evidence integrity | Commitments and historical verification for stored evidence, plus a scoped source identity. | Independent business-outcome verification or physical crash durability from live readback alone. |
| Independently verified outcome | An approved, bound read-only provider exchange under current L3 verifier authority, preserved as separate evidence. | Authority to execute business writes or infer all future outcomes. |
| Predicted, observed and established change impact | Hypothesis, observational regression signal, or experiment-linked effect, respectively. | Causality from a simple before/after observation. |
| Authorized execution and governance | The existing authoritative state machine admits, journals, fences, reconciles and suspends uncertain effects. | Automatic retry of consequential effects with unknown outcomes. |

Connection status has separate levels: discoverable catalog entry, schema-valid configuration, authenticated connection, completed exchange, current verifier authority and independently verified outcome. Report counts for each level separately from the live API, never collapse them into “integrations.” Observation-only connections stay observation-only until fresh provider-account authority and human approval are established. The current supported mechanisms are native OTLP, bounded HTTP/OpenAPI pull, HMAC webhook and approved read-only HTTP verification. The unsupported list in `CAPABILITIES.md` is part of this contract.

The product must say “unknown,” “incomplete,” “observed,” or “not established” whenever the evidence warrants it. The current synthetic intelligence evaluation is tied with a first-error-span root-service baseline and about 64.5% category accuracy, so the product cannot claim superior diagnosis. Verified outcomes, causal impact, sustained throughput and cost reduction require separate measured oracles and denominators.

This contract becomes externally validated only after unassisted supported integrations, original independent acceptance, genuine-provider checks and equivalent-quality customer comparisons. The founder protocol in `CUSTOMER_VALIDATION.md` records the evidence required without inventing adoption or willingness to pay.
