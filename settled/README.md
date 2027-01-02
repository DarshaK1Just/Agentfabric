# settled: once per debt, across many machines

Agents ask for a debt to be paid, for example "the refund for order A17". However many agents ask, however often, and whatever crashes, it is paid once. When nobody can know whether it was paid, the answer is `unsure`, never a guess.

```mermaid
flowchart LR
  A[Agents] -->|one or up to 1000 per call| B[API x3]
  B <-.->|final answers| R[(Redis)]
  B -->|stored on 2 of 3 brokers, then accepted| K[(Kafka: one topic per cell)]
  K --> W[Workers x1 to 8]
  W -->|1. claim: unique key| P[(PostgreSQL: one per cell)]
  W -->|2. send once| M[Payment provider]
  W -->|3. record what was learned| P
  Q[KEDA] -. queue length .-> W
```

Debts are split by key into **cells**. Each has its own database and queue, so a cell whose database is down stops only its own debts, and more cells mean more speed. The number of cells can never change, because the same debt would then be looked for in another database and paid again. Every database remembers which cell it is and refuses to be used as another. Start with more cells than servers and move whole databases as load grows.

## Who is trusted with what

**Only PostgreSQL decides who may send.** A debt's key is unique, so of all workers holding a request, one inserts the row and gets permission. This is why the rest may fail freely:

| What goes wrong | What happens |
|---|---|
| Kafka delivers a request twice | The row exists; nothing is sent. |
| A worker dies before claiming | Kafka hands the request to another worker. |
| A worker dies after claiming | Its lease runs out and another worker takes over. If the provider honours keys, the same key is sent again. If not, the debt becomes `unsure`, because the dead worker may have paid. |
| A reply is lost | The same two cases. |
| The provider has forgotten the key by now | It is not sent again: a forgotten key is a new payment. |
| Someone asks for other terms | Recorded as a conflict, never paid. |
| A PostgreSQL is away | The API keeps accepting; workers of that cell wait, the others carry on. |
| Redis is away, empty or slow | Everything still works, with more load on Kafka and PostgreSQL. It holds only final answers, which never change, and can never permit a payment. |
| A process is set up with another number of cells | It is refused, or its requests are passed to the right cell. |
| A caller hangs up | A payment in progress is finished and recorded. |

Leases decide how soon work is picked up, not whether it is safe.

**A trap in Go itself.** Go's HTTP client silently repeats a request that carries an `Idempotency-Key` if a reused connection drops, because it assumes the server honours the key. A provider that ignores keys would then pay twice from one call. [`provider/client.go`](provider/client.go) prevents it, and a test shows an ordinary client turning 2 requests into 3.

## What broke, and why

The first version accepted 10,000 requests a second but paid only 660 debts a second. Each limit was found by measuring, and fixed before looking for the next:

| What broke | Root cause | Fix | Result |
|---|---|---|---|
| Paying: 660 debts/s with idle processors | Each batch waited for its slowest payment | Claiming, sending and recording run side by side | 11,750/s from one worker |
| PostgreSQL busy with little to show | It planned the update while the table was empty, chose to read the whole table, and kept that plan | Full-table plans are switched off for this service | half the processor time for the same work |
| 1 call in 100 took 210 ms | All in the first second: a new API copy connected to Kafka while callers waited | It warms up before reporting ready | 37 ms at 75,000/s, 13 ms at 40,000/s |
| One database is one limit | Every debt went through it | Cells | two databases: 75,000/s |
| Agents asking again cost as much as new debts | Every repeat went through Kafka and PostgreSQL | Redis remembers final answers | with 60% repeats: half the PostgreSQL work, a quarter of Kafka's |
| On Kubernetes, a few calls hung for 15 s | Linux dropped packets when its queue was full, and the cluster hit its processor limit | Callers wait 3 s and ask again, which is always safe | slowest answer 3.7 s, also during kills |

## What was measured

One 16-thread desktop, which also ran the load tester. Each debt is requested by 3 agents. The simulated provider takes about 20 ms, loses 2% of replies after paying and fails 2% of requests before paying. The judge is the provider's ledger, not this service's databases. All numbers: [`settled-results.json`](../benchmarks/settled-results.json).

**Ten million.** 10,050,000 requests at 75,000 a second, 100 per call, one API process, one worker process, two databases:

| Accepted | Half within | 99% within | Slowest | Debts | Paid twice | Lost or wrong | All paid |
|---|---|---|---|---|---|---|---|
| all | 5.9 ms | 14.6 ms | 59 ms | 3,350,000 | **0** | 0 | 7 s after the last request |

In this run PostgreSQL and Kafka kept their files **in memory**, to measure the software rather than a small, nearly full desktop SSD, whose safe-write speed falls from 352 to 30 MB/s after a few seconds. On that SSD, 40,000 a second was tested for 12 seconds only (99% within 9.5 ms). A server needs disks that keep their speed.

| Other runs | Accepted | Half within | 99% within |
|---|---|---|---|
| 20,000/s, one request per call | all | 3.3 ms | 31 ms |
| 40,000/s, 100 per call | all | 4.9 ms | 13 ms |
| Kubernetes on the SSD, 75,000/s for 15 s, 100 per call | all, 1,600 asked again | 93 ms | 1,105 ms |

On Kubernetes everything shares one computer, including three brokers that each store every request, and it shows in the waiting times.

**Killing things.** Kubernetes, 5,000 requests a second for 45 seconds, killing without warning eight workers, a broker, Redis, an API copy and both databases:

| Provider | Debts | Settled | Unsure | Paid twice | Lost or wrong |
|---|---|---|---|---|---|
| honours keys | 60,000 | 60,000 | 0 | **0** | 0 |
| ignores keys | 60,000 | 57,277 | 2,723 | **0** | 0 |
| ignores keys, workers told otherwise (12 s, nothing killed) | 16,000 | 16,000 | 0 | 291 | 0 |

The last row is a deliberate mistake that shows the check works.

## With real AI agents

1,000 made-up refund tickets, each given to three agents running a real model (Qwen2.5 0.5B on vLLM, one laptop GPU). Each agent decides the refund itself. The same decision then goes straight to a provider that honours keys, with a key made from the request, and also through this service:

| Temperature | Orders with a decision | Agents disagreed on the amount | Paid twice, direct | Paid twice, settled | Model, half within | Settled, half within |
|---|---|---|---|---|---|---|
| 0.7 | 984 | 862 | 862 | **0** | 265 ms | 4.7 ms |
| 0 | 993 | 140 | 140 | **0** | 214 ms | 3.1 ms |

A key made from the request fails as soon as two agents word it differently, and that happens even at temperature 0. Naming the debt after the order is what prevents it; a provider key made only from the order would help here too, as long as the provider keeps it. This service settles **which** decision counts, the first, and records the others as conflicts. It does not make the decision right: this is a very small model, and the shop's own limit rejected 489 of its 3,000 answers at 0.7. Code: [`live_agents.py`](../benchmarks/live_agents.py).

## Seeing inside it

`deploy/demo.sh up` ends with a Grafana dashboard at <http://127.0.0.1:3300>, fed by 50 requests a second for 30 minutes (`load` and `chaos` stop that traffic and send their own). It needs no sign-in, is read-only and listens on this machine only. Jaeger is at <http://127.0.0.1:16686>. A cluster made by an earlier version lacks these two ports: run `down` first.

Every API and worker process serves Prometheus metrics on `:9090/metrics`.

| Question | Metric |
|---|---|
| How many calls, how fast, answered how? | `settled_http_seconds{route,code}` |
| How many debts were given permission to send? | `settled_claims_total{kind}`: `new`, or `taken over` from a quiet sender |
| How did they end? | `settled_outcomes_total{state}`: `settled`, `refused`, `unsure`, `cancelled`, or `retry` |
| How many wait for a person? | `settled_unsure_debts{cell}` |
| Are workers keeping up? | `settled_consumer_lag{cell}` |
| Is the provider slow or losing replies? | `settled_provider_seconds{result}`: `ok`, `refused` or `lost` |

The API measures the last two gauges from the database and from Kafka every 5 seconds, so they are there when no worker is. Every API copy reports the same value: take `max`, not `sum`. Workers save their reading position once a second, so a healthy lag is about a second of traffic, not zero. Counters restart at zero when a process does, including one that was killed.

**Traces** follow one debt across processes. The API puts the W3C `traceparent` in the Kafka record's headers, and the worker continues from it:

```
settled-api     POST /v1/debts
settled-api       kafka publish
settled-worker      claim          granted, or the debt was already taken
settled-worker      provider pay   one per attempt
settled-worker      record         the commit, shared with the rest of its batch
```

Tracing is off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set (OTLP over HTTP). `OTEL_TRACES_SAMPLER` and `OTEL_TRACES_SAMPLER_ARG` choose the share kept; the demo keeps 1 in 100, changed with `TRACE=1 deploy/demo.sh up`. Spans carry the debt's key, never its name or terms. If the collector is slow or away, spans are dropped and payments carry on. A retry that a sweep starts is not traced, because the database does not store the trace.

### What it costs

Isolated, measuring and tracing one API call adds (`go test -run='^$' -bench=Observe -benchmem -count=8 ./api`, fastest of 8):

| | Time | Allocations |
|---|---|---|
| Nothing added | 0.06 µs | 0 |
| Metrics, tracing off | 0.95 µs | 9 (632 B) |
| Tracing on, call not sampled | 0.88 µs | 8 (536 B) |
| Call sampled, not counting the export | 1.8 µs | 10 (1.3 kB) |

End to end, no cost could be told apart from noise. One API, one worker and one database ran as plain processes on a Core Ultra 7 255H (16 threads) that was busy with other work (load average 15 to 25), at 2,000 requests a second for 20 seconds, five interleaved rounds each. CPU is that of the API and worker together:

| | CPU per request, median (range) | Half within | 99% within, median |
|---|---|---|---|
| Before this change | 262 µs (222 to 309) | 3.2 ms | 15 ms |
| Metrics, tracing off | 283 µs (211 to 296) | 3.1 ms | 14 ms |
| 1 in 100 traced | 280 µs (224 to 311) | 2.9 ms | 25 ms |
| Every call traced | 276 µs (226 to 331) | 2.8 ms | 12 ms |

The medians sit 5 to 8% above the old code, but one build varied by 40% between rounds and tracing everything came out cheaper than tracing nothing, so this run cannot resolve a difference that small. The old code already had three metrics. The highest rates on this page were measured before this change and have not been repeated with it.

## Run it

```bash
deploy/demo.sh up                      # Docker and kind; about 4 minutes the first time, then open http://127.0.0.1:3300
RATE=5000 FOR=30s deploy/demo.sh load
KEYS=ignored deploy/demo.sh chaos      # KEYS=lied must fail
deploy/demo.sh down
```

Tests need a throwaway PostgreSQL, Kafka and Redis: set `SETTLED_TEST_DATABASE_URL`, `SETTLED_TEST_KAFKA` and `SETTLED_TEST_REDIS`, then `go test -race ./...`. Without them those tests are skipped; `SETTLED_REQUIRE_FULL=1` makes that an error.

| Call | Meaning |
|---|---|
| `POST /v1/debts` `{"namespace","debt","terms"}` | Ask. Repeating it is always safe. Amounts are whole numbers in the smallest unit. |
| `POST /v1/debts/batch` `{"requests":[...]}` | Up to 1000 at once, each with its own answer |
| `GET /v1/debts?namespace=&debt=` | `sending`, `settled`, `refused`, `unsure` or `cancelled` |
| `POST /v1/resolve` `{"namespace","debt","happened","by"}` | A person who looked closes an `unsure` debt |

## Limits

- The provider is simulated. No real payment company has been connected.
- The whole cluster is one computer. Killing a pod is tested; losing a machine, a disk or the network between sites is not.
- Each PostgreSQL in the demo has one copy. They are the part that must not lose data, so use managed ones with synchronous copies.
- `-provider-honours-keys` must be true to life and the same for every process on one database. A wrong value pays twice, as shown above.
- Someone who pays by hand, outside this service, is not covered.
- One shared token guards the API, and traffic inside the cluster is not encrypted.
- Python's Settle and this service derive the same key but keep separate records. Do not use both for the same debt with a provider that ignores keys.
- Nothing sits behind a CDN: the answers are private and change, so a shared cache at the edge would be wrong.
- Sustained load over hours, and more than two cells, have not been measured.
