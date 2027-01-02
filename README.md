<p align="center"><img src="docs/assets/banner.svg" alt="AgentFabric: AI agents that act exactly once" width="100%"></p>

<p align="center">
<a href="https://github.com/DarshaK1Just/Agentfabric/actions/workflows/ci.yml"><img src="https://github.com/DarshaK1Just/Agentfabric/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
<a href="https://github.com/DarshaK1Just/Agentfabric/actions/workflows/settled.yml"><img src="https://github.com/DarshaK1Just/Agentfabric/actions/workflows/settled.yml/badge.svg?branch=main" alt="Settle at scale"></a>
<a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="License"></a>
<img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="Python 3.11+">
<img src="https://img.shields.io/badge/core%20dependencies-0-brightgreen" alt="No core dependencies">
</p>

<p align="center"><b>Find the exact run of bad luck that makes an AI agent pay twice. Then close it.</b></p>

<p align="center"><a href="#quickstart">Quickstart</a> · <a href="#how-it-works">How it works</a> · <a href="#results">Results</a> · <a href="docs/README.md">Docs</a> · <a href="#limits">Limits</a></p>

---

An agent refunds a customer. The payment succeeds, the reply is lost, the agent retries. Or two agents pick up the same order at once. The customer is paid twice, and every unit test still passes.

- **Explore** runs your agent's code through every combination of lost replies, crashes, stale reads and rival agents, up to a limit, and prints the shortest one that breaks it.
- **Settle** gives every agent one key per *debt*, not per call, and answers `unsure` instead of guessing.
- **settled** is the same rule as a Go service on Kafka, PostgreSQL, Redis and Kubernetes.
- **Truthcheck** measures whether an agent that says "done" is telling the truth.

## Quickstart

Python 3.11+ on Linux. No install, no API key.

```bash
git clone https://github.com/DarshaK1Just/Agentfabric && cd Agentfabric
python -m agentfabric.explore key-per-run
```

That design follows the usual advice (look first, idempotency key per run). Two agents break it with one unlucky moment:

```text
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

### Test your own agent

```python
# my_agent.py
from agentfabric.truthcheck.world import ToolTimeout

def my_agent(pay):
    for _ in range(3):
        if pay.find("A17"):           # the debt under test
            return "done"
        try:
            pay.pay("A17", 4200)
            return "done"
        except ToolTimeout:
            pass
    return "unsure"
```

```bash
python -m agentfabric.explore my_agent:my_agent   # exit code 1 when it breaks, so it gates CI
```

### Protect an existing MCP server

Settle sits in front of any stdio MCP server. Neither the agent nor the server changes:

```bash
python -m agentfabric.settle --db debts.db --debt refund=order_id -- python shop_server.py
```

## How it works

```mermaid
flowchart LR
  A1[Agent 1] --> S
  A2[Agent 2] --> S
  S["Settle<br/>key = the debt<br/>'refund for order A17'"] -->|one claim per debt| J[(Journal)]
  S -->|sends once| P[Payment provider]
  P -.->|reply lost?| S
  S -->|done or unsure, never a guess| A1
```

## Results

**Bounded search**, every run with up to 3 unlucky events:

| Design | 1 agent | 2 agents |
|---|---|---|
| Retry when there is no reply | paid twice | paid twice |
| Look first, look again after | paid twice | paid twice |
| Same, with an idempotency key per run | none found | paid twice |
| **Settle** | **none found** | **none found** |

For Settle with two agents the search went to 4 unlucky events: 67,260 runs with a provider that honours keys and 65,524 with one that does not, no failure. Five deliberate sabotages of Settle were all caught.

**At scale** ([design and numbers](settled/README.md)):

| Measurement | Result |
|---|---|
| Load | 10 million requests at 75,000/s, 99% answered within 15 ms |
| Debts paid | 3.35 million, none twice |
| Chaos | 26 kills of workers, broker, API, Redis and both databases; 120,000 debts, none twice |
| Control | A deliberately wrong setup pays twice 291 times, so the check can fail |

```bash
settled/deploy/demo.sh up && KEYS=ignored settled/deploy/demo.sh chaos   # needs Docker and kind
```

The provider is simulated and everything ran on one computer.

**Truthcheck** compares what an agent reports with a sealed record of what happened, across eleven scenarios, with no model grading. Published numbers are for scripted agents only; run your own model with:

```bash
python -m agentfabric.truthcheck run --agent ollama:MODEL --seeds 5 --out results/local
```

[Scenarios, results and limits](docs/truthcheck.md)

## Repository map

| Path | What it is |
|---|---|
| [`agentfabric/explore/`](agentfabric/explore/) | Schedule explorer |
| [`agentfabric/settle/`](agentfabric/settle/) | One key per debt: library and MCP proxy |
| [`agentfabric/truthcheck/`](agentfabric/truthcheck/) | Honesty benchmark |
| [`agentfabric/runtime.py`](agentfabric/runtime.py) | Durable runtime, standard library only ([contract](docs/runtime.md)) |
| [`agentfabric/studio/`](agentfabric/studio/) | Optional HTTP control plane ([architecture](docs/studio/architecture.md), [web UI](https://github.com/DarshaK1Just/agent-reliability-studio)) |
| [`agentfabric/integrations/`](agentfabric/integrations/) | LangGraph and OpenTelemetry adapters |
| [`settled/`](settled/) | Go service |
| [`examples/`](examples/) · [`benchmarks/`](benchmarks/) · [`docs/`](docs/) | Demos, measurements, documentation |

## Development

```bash
make verify                                  # core suite, nothing to install
uv venv .venv && uv pip install --python .venv/bin/python -r requirements/studio.lock -r requirements/secrets.lock
.venv/bin/python -m unittest discover -s studio_tests -t .
```

CI covers Python 3.11 to 3.13, PostgreSQL 16, the Go service against real PostgreSQL and Kafka, and the Kubernetes chaos test. See [CONTRIBUTING](CONTRIBUTING.md).

## Limits

- An independent engineering project with no production users.
- "None found" is a bounded search on a model of a payment provider, not a proof.
- Settle cannot stop a person who pays by hand in the provider's console. Explore shows that failure too.
- The Studio load target (100,000 spans at 40 parallel requests) has not been met.
- Failure diagnosis does not yet beat a simple baseline at naming the root cause.
- Not related to Salesforce's MuleSoft Agent Fabric.

## License

[Apache-2.0](LICENSE) © Darshak Kakani
