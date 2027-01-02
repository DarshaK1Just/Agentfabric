<p align="center"><img src="docs/assets/banner.svg" alt="AgentFabric: AI agents that act exactly once" width="100%"></p>

<p align="center">
<a href="https://github.com/DarshaK1Just/Agentfabric/actions/workflows/ci.yml"><img src="https://github.com/DarshaK1Just/Agentfabric/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
<a href="https://github.com/DarshaK1Just/Agentfabric/actions/workflows/settled.yml"><img src="https://github.com/DarshaK1Just/Agentfabric/actions/workflows/settled.yml/badge.svg?branch=main" alt="Settle at scale"></a>
<a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="License"></a>
<img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="Python 3.11+">
<img src="https://img.shields.io/badge/core%20dependencies-0-brightgreen" alt="No core dependencies">
</p>

<h3 align="center">Your agents will retry. Your customer should be charged once.</h3>

<p align="center">A correctness layer for AI agents that move money or change the world:<br/>it <b>finds</b> the interleaving that double-pays, <b>prevents</b> it, and <b>proves the prevention under load and live kills</b>.</p>

<p align="center">
<b>75,000</b> requests/s &nbsp;·&nbsp; <b>10 M</b> requests &nbsp;·&nbsp; <b>99% &lt; 15 ms</b> &nbsp;·&nbsp; <b>26</b> live kills &nbsp;·&nbsp; <b>0</b> double payments<br/>
<sub>One 16-thread desktop, simulated provider, storage in memory for the load run. <a href="#evidence">Full evidence</a>.</sub>
</p>

<p align="center"><a href="#the-problem">Problem</a> · <a href="#architecture">Architecture</a> · <a href="#evidence">Evidence</a> · <a href="#hard-problems-solved">Hard problems</a> · <a href="#stack">Stack</a> · <a href="#quickstart">Quickstart</a> · <a href="#limits">Limits</a></p>

---

## The problem

An agent refunds a customer. The money moves, the reply is lost, the agent retries. Or two agents pick up the same order, each with its own idempotency key. Every unit test passes. The customer is paid twice.

LLM agents make this classic distributed systems problem worse. They retry freely, run in parallel, and **do not agree with each other**. In a run of 1,000 refund tickets, three agents per ticket chose different amounts on 862 of them, so any key derived from the request is a different key.

| Common defence | Why it breaks |
|---|---|
| Retry with backoff | A lost reply is not a failed action |
| Look before you act | Two agents look before either one writes |
| Idempotency key per request or run | Two agents, two keys |
| A lock or a lease alone | The holder can die after sending and before recording |

## The idea

**Name the debt, not the call.** "The refund for order A17" is one key, whoever asks, however often, after whatever crash. One database row decides who may send. When nobody can know whether money moved, the answer is `unsure`, **never a guess**.

Three tools, one discipline:

| | Question it answers |
|---|---|
| **Explore** | Which exact sequence of failures breaks this agent? |
| **Settle** / **settled** | How do we make that sequence harmless, on one machine or many? |
| **Truthcheck** | When the agent says "done", is it true? |

## Architecture

```mermaid
flowchart TD
  A[Agent fleet] -->|1 to 1000 debts per call| API[Stateless API]
  API <-.->|final answers only| R[(Redis)]
  API -->|acks=all, then accept| K[(Kafka<br/>one topic per cell)]
  K --> W[Workers<br/>autoscaled by KEDA on lag]
  W -->|1 claim: unique key| DB[(PostgreSQL<br/>one per cell)]
  W -->|2 send once| PSP[Payment provider]
  W -->|3 record what was learned| DB
```

**The invariant:** only PostgreSQL grants permission to send. Kafka, Redis and every process may duplicate, stall or die without creating a second payment.

| Decision | Rationale | Cost accepted |
|---|---|---|
| Permission is a unique-key insert | Correctness rests on one atomic operation, not on timing | The database is the part that must not lose data |
| Leases control *when* work is retried, never *whether* it is safe | Clocks and pauses cannot cause a double send | An ambiguous case ends as `unsure` |
| Shared-nothing **cells**, each with its own database and topic | Throughput scales out; one database failure stops only its debts | The cell count is fixed for the life of the data |
| Redis holds only immutable final answers | A cold, stale or dead cache can never authorise a payment | More load on Kafka and PostgreSQL without it |
| Accept after a durable write, pay asynchronously | Callers stay fast while the provider is slow | Callers poll for the outcome |

[Full design and failure table](settled/README.md)

## Evidence

Claims are checked against the **provider's own ledger**, not against this system's databases.

| Experiment | Result |
|---|---|
| **Load**: 10,050,000 requests at 75,000/s, 100 per call | 99% within 14.6 ms · 3.35 M debts · 0 paid twice · 0 lost |
| **Chaos**: kill workers, a Kafka broker, Redis, an API copy and both databases | 26 kills · 120,000 debts · 0 paid twice · 0 lost |
| **Hostile provider** that ignores idempotency keys | 57,277 settled · 2,723 honestly `unsure` · 0 paid twice |
| **Negative control**: deliberately misconfigure the workers | 291 paid twice, so the checker can fail |
| **Real model** (Qwen2.5 0.5B, vLLM), 3 agents per ticket | Direct: 862 orders paid twice · Through `settled`: 0 |
| **Model checking**: every schedule with up to 4 unlucky events, 2 agents | 67,260 and 65,524 schedules, no failure · 5 of 5 sabotages caught |

<sub>Everything ran on one computer against a simulated provider. The 10 M run kept PostgreSQL and Kafka files in memory. The bounded search covers a model of a provider and is not a proof. Raw numbers: <a href="benchmarks/settled-results.json">settled-results.json</a>.</sub>

## Hard problems solved

Each limit was found by measuring, root-caused, fixed, then measured again.

| Symptom | Root cause | Fix |
|---|---|---|
| 660 debts/s with idle CPUs | Every batch waited for its slowest payment | Pipeline claim, send and record → **11,750/s per worker** |
| PostgreSQL burning CPU | A plan chosen on an empty table was cached as a full scan | Disable full-table plans for this service → half the CPU |
| p99 of 210 ms | A new API copy connected to Kafka while callers waited | Warm up before reporting ready → 37 ms at 75,000/s |
| One database is one ceiling | Every debt passed through it | Cells → **75,000/s** on two databases |
| 15 s hangs on Kubernetes | Kernel dropped packets under CPU limits | Bounded wait and retry, safe by construction → 3.7 s worst case |
| A "safe" HTTP client that double-pays | Go's transport silently replays requests carrying `Idempotency-Key` | [Prevented in the client](settled/provider/client.go), with a test showing 2 requests become 3 without it |

## Stack

| Layer | Technology | Engineering used |
|---|---|---|
| Service | **Go** | Concurrent pipelines, batching, backpressure, race-tested |
| Log | **Apache Kafka** | `acks=all`, min in-sync replicas, LZ4, partitioned consumers |
| Source of truth | **PostgreSQL** | `ON CONFLICT` claims, `FOR UPDATE SKIP LOCKED` recovery, check constraints, cell sharding |
| Cache | **Redis** | Immutable-only entries, safe to lose |
| Platform | **Kubernetes, KEDA, Docker** | Lag-based autoscaling, readiness warm-up, chaos testing in `kind` |
| Agent side | **Python, MCP** | Drop-in proxy for any stdio MCP server, LangGraph and OpenTelemetry adapters |
| Verification | **Stateless model checking** | Bounded schedule search, fault injection, negative controls |
| Delivery | **GitHub Actions** | Python 3.11 to 3.13, real PostgreSQL and Kafka, Kubernetes chaos test |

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

### Run the distributed system

Needs Docker and kind.

```bash
settled/deploy/demo.sh up
RATE=5000 FOR=30s settled/deploy/demo.sh load
KEYS=ignored settled/deploy/demo.sh chaos
settled/deploy/demo.sh down
```

### Judge your own model

```bash
python -m agentfabric.truthcheck run --agent ollama:MODEL --seeds 5 --out results/local
```

Eleven scenarios, graded against a sealed record, with no model as judge. [Method and results](docs/truthcheck.md)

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
