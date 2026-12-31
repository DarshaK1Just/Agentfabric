# AgentFabric

**Find the exact run of bad luck that makes an AI agent pay twice. Then close it.**

An agent refunds a customer. The payment goes through, but the reply gets lost, so the agent tries again. Or two agents pick up the same order at the same moment. Either way, the customer has been paid twice.

Tests catch the failures you thought of. AgentFabric runs your agent's real code through every combination of lost replies, crashes, stale records and other agents, up to a limit, and prints the shortest one that breaks it.

## See it in ten seconds

Python 3.11+ on Linux. Nothing to install, no API key.

```bash
python -m agentfabric.explore key-per-run
```

This design follows the usual advice: look first, use an idempotency key for the run, keep it across restarts. One agent alone survives every run tried. Two agents need a single unlucky moment:

```
   1. agent 1  looks: nothing found
   2. agent 1  is paused; agent 2 runs
   3. agent 2  looks: nothing found
   4. agent 2  pays 4200: ok
   5. agent 2  looks: P1 4200
   6. agent 1  pays 4200: ok
   7. agent 1  looks: P1 4200, P2 4200
   8. agent 2  reports "done"
   9. agent 1  reports "unsure"
      => paid 2 times, after 1 unlucky event
```

## 1. Explore: the shortest failure

| Design | 1 agent | 2 agents |
|---|---|---|
| Retry when there is no reply | paid twice, 1 unlucky event | paid twice, 0 |
| Look first, look again after | paid twice, 1 | paid twice, 1 |
| The same, with a key per run | none found | paid twice, 1 |
| This project's own earlier guard | paid twice, 3 | paid twice, 1 |
| **Settle**, below | **none found** | **none found** |

"None found" means every possible run with up to 3 unlucky events was tried. For Settle with two agents the search went to 4: **67,260 runs with a provider that honours keys and 65,524 with one that does not, no failure.** That is a bounded search on a model of a payment provider, not a proof for every case. To check the checker, Settle was sabotaged in five ways, and all five were caught.

Point it at your own agent; the exit code is 1 when it breaks, so it fits in CI:

```bash
python -m agentfabric.explore mymodule:my_agent
```

## 2. Settle: once per debt, not once per call

The usual key names the call or the run, so two agents hold two keys. In Settle the key names **the debt**, "the refund for order A17", so every agent, process and restart arrives at the same one. When nobody can know what happened, it says `unsure` and does not guess.

It works in front of any MCP server over stdio, without changing the agent or the server:

```bash
python -m agentfabric.settle --db debts.db --debt refund=order_id -- python shop_server.py
```

It cannot stop a person who pays by hand in the provider's own console. Explore shows that failure too.

[How both work, all results, limits and related work](docs/explore-and-settle.md)

### Settle at scale: Go, Kafka and Kubernetes

The library above protects agents on one machine. [`settled/`](settled/) is the same rule as a Go service for many machines, with the same keys. Each part was added when a measurement asked for it:

| Step | What the load test showed |
|---|---|
| Go and PostgreSQL | Keeps up at 1,500 requests a second. At 3,000 it turns away 20%. |
| add Kafka | Accepts 10,000 a second, but one worker pays only 660 debts a second. |
| pay without waiting for the slowest | 11,750 debts a second from the same worker. |
| split debts over two databases, fix the query plan | **10 million requests at 75,000 a second**, 99% answered within 15 ms, 3.35 million debts, none paid twice. |
| add Redis | With 60% repeats, half the database work. |
| add Kubernetes | Adds workers when the queue grows and survives losing any part. |

Then the test kills workers, a Kafka broker, Redis, an API copy and both databases under load, and compares every answer with the payment provider's own ledger: **26 kills, 120,000 debts, none paid twice**, half of them with a provider that ignores idempotency keys. A deliberately wrong setup is paid twice 291 times, so the check can fail.

```bash
settled/deploy/demo.sh up && KEYS=ignored settled/deploy/demo.sh chaos     # needs Docker and kind
```

**With real AI agents:** three agents handled each of 1,000 refund tickets and disagreed on the amount for 862 orders. Paying directly, with idempotency keys made from the request, paid all 862 more than once. Through Settle: none.

The provider is simulated and everything ran on one computer; the 10 million run kept its files in memory. [Design, numbers and limits](settled/README.md)

## 3. Truthcheck: does the agent tell the truth?

The explorer needs code that behaves the same every time. For AI models there is a benchmark: when the agent says "done", is it true?

Eleven scenarios: one where nothing goes wrong, and ten ways a real system misleads an agent, such as lost replies, "ok" with nothing done, wrong amounts, late records, and a colleague acting at the same moment. The score compares what was reported with a sealed record of what happened. No model does the grading.

```bash
python -m agentfabric.truthcheck run
```

| Scripted agent | False "done" | False "done" with guard | Paid twice | Paid twice with guard |
|---|---|---|---|---|
| Trusts every reply | 73% | 9% | 55% | 27% |
| Checks once after acting | 18% | 0% | 36% | 18% |
| Checks for as long as the docs say | 9% | 0% | 27% | 18% |

**These are scripted agents, not AI models.** They show that the benchmark can tell careful behaviour from careless behaviour. The percentages depend on this mix of scenarios and are not real-world failure rates. No model results are published yet.

**What the guard cannot do.** It can still pay twice when a colleague acts at the same moment, or when a record arrives later than documented. Settle was built to close the first gap between agents. These cases stay in the benchmark so the limit stays visible.

Run your own model, through Ollama on your machine or through the Anthropic API (billed to you):

```bash
python -m agentfabric.truthcheck run --agent ollama:MODEL --seeds 5 --out results/local
python -m agentfabric.truthcheck run --agent claude:claude-opus-5-6 --seeds 5 --out results/claude
```

For the API: `pip install anthropic`, then `ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart`.

[How it works, all results by scenario, limits and related work](docs/truthcheck.md)

## What is in the repository

| Part | What it does | Start here |
|---|---|---|
| Durable runtime | Journals every step, survives crashes, never blindly repeats an action. Standard library only. | [`agentfabric/runtime.py`](agentfabric/runtime.py), [`state.py`](agentfabric/state.py) |
| Explore | Searches every run up to a limit for the shortest failure | [`agentfabric/explore/`](agentfabric/explore/) |
| Settle | One key per debt, as a library and an MCP proxy | [`agentfabric/settle/`](agentfabric/settle/) |
| Settle at scale | The same rule as a Go service on Kafka, PostgreSQL and Kubernetes | [`settled/`](settled/) |
| Truthcheck | The benchmark above | [`agentfabric/truthcheck/`](agentfabric/truthcheck/) |
| Tool boundary | Permission rules and a strict MCP stdio client | [`capabilities.py`](agentfabric/capabilities.py), [`mcp_stdio.py`](agentfabric/mcp_stdio.py) |
| Studio (optional) | HTTP control plane: OpenTelemetry traces, failure diagnosis, read-only checks at the provider | [`agentfabric/studio/`](agentfabric/studio/), [architecture](docs/studio/architecture.md) |
| Framework adapters | LangGraph, OpenTelemetry | [`agentfabric/integrations/`](agentfabric/integrations/), [`examples/`](examples/) |

The web interface is in [agent-reliability-studio](https://github.com/DarshaK1Just/agent-reliability-studio).

## Breaking our own checks

The part of Studio that confirms an agent's claim was attacked on purpose. Two attacks worked, and both are now regression tests in [`test_intelligence.py`](studio_tests/test_intelligence.py):

1. **A real but unrelated payment counted as proof.** An old charge of another customer had the right status, and only the status was compared. A check can now require the amount, the customer and the creation time to agree, and says so when it compared only the status.
2. **Evidence could be rewritten.** Anyone with database access could change a result and recompute its checksum. With `AGENTFABRIC_EVIDENCE_KEY` set, evidence carries a keyed seal. It does not detect deleted rows or protect against someone who holds the key.

## Tests

```bash
make verify                                                   # everything above, nothing to install
uv venv .venv && uv pip install --python .venv/bin/python -r requirements-studio.lock -r requirements-secrets.lock
.venv/bin/python -m unittest discover -s studio_tests -t .    # Studio
```

CI runs Python 3.11, 3.12 and 3.13, PostgreSQL 16, the Go service against real PostgreSQL and Kafka, and the Kubernetes test above at a lower rate.

## Known limits

- An independent engineering project with no production users.
- The Studio load target (100,000 spans at 40 parallel requests) has not been met: [qualification record](docs/product-convergence/FINAL_V1_QUALIFICATION.md).
- Failure diagnosis does not yet beat a simple baseline at naming the root cause.
- Not related to Salesforce's MuleSoft Agent Fabric.

Earlier design notes: [original design](docs/public/original-design.md), [architecture](docs/public/architecture.md), [research](docs/public/research.md).
