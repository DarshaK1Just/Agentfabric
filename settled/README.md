# settled: once per debt, across many machines

Agents ask for a debt to be paid, for example "the refund for order A17". However many agents ask, however often, and whatever crashes, it is paid once. When nobody can know whether it was paid, the answer is `unsure`, never a guess.

```mermaid
flowchart LR
  A[Agents] -->|POST /v1/debts| B[API x3]
  B -->|stored on 2 of 3 brokers, then 202| K[(Kafka)]
  K --> W[Workers x1 to 8]
  W -->|1. claim: unique key| P[(PostgreSQL)]
  W -->|2. send once| M[Payment provider]
  W -->|3. record what was learned| P
  Q[KEDA] -. queue length .-> W
```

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
| PostgreSQL is away | The API keeps accepting; workers wait. |
| A caller hangs up | A payment in progress is finished and recorded. |

Leases decide how soon work is picked up, not whether it is safe.

**A trap in Go itself.** Go's HTTP client silently repeats a request that carries an `Idempotency-Key` if a reused connection drops, because it assumes the server honours the key. A provider that ignores keys would then pay twice from one call. [`provider/client.go`](provider/client.go) prevents it, and a test shows an ordinary client turning 2 requests into 3.

## What was measured

One 16-thread desktop, which also ran the load tester. Each debt is requested by 3 agents. The simulated provider takes about 20 ms, loses 2% of replies after paying and fails 2% of requests before paying. All numbers: [`settled-results.json`](../benchmarks/settled-results.json).

| Requests a second | Without Kafka: turned away, p99 | With Kafka: turned away, p99 | With Kafka, one worker: all paid after |
|---|---|---|---|
| 1,500 | 0%, 638 ms | 0%, 13 ms | 11 s |
| 3,000 | 20%, 1,339 ms | 0%, 6 ms | 14 s |
| 5,000 | 18%, 965 ms | 0%, 6 ms | 22 s |
| 10,000 | not run | 0%, 6 ms | 43 s |

The two answers mean different things: without Kafka the caller learns the payment was made, with Kafka only that the request is safely stored. Kafka makes accepting fast. It does not make paying fast; more workers do. One worker is slow because each batch waits for its slowest payment.

On Kubernetes, at 10,000 a second for 15 seconds, nothing was turned away, p99 was 304 ms, and everything was paid 24 seconds after the start. Replacing every API copy during a run lost no request.

**Chaos.** 3,000 requests a second for 45 seconds, killing without warning nine workers, a broker, an API copy and PostgreSQL:

| Provider | Debts | Settled | Unsure | Paid twice | Lost or wrong |
|---|---|---|---|---|---|
| honours keys | 45,000 | 45,000 | 0 | **0** | 0 |
| ignores keys | 45,000 | 43,133 | 1,867 | **0** | 0 |
| ignores keys, workers told otherwise (10 s, nothing killed) | 6,666 | 6,666 | 0 | 150 | 0 |

The last row is a deliberate mistake that shows the check works. The judge is the provider's ledger, not this service's database.

## Run it

```bash
deploy/demo.sh up                      # Docker and kind; about 4 minutes the first time
RATE=5000 FOR=30s deploy/demo.sh load
KEYS=ignored deploy/demo.sh chaos      # KEYS=lied must fail
deploy/demo.sh down
```

Tests need a throwaway PostgreSQL and Kafka: set `SETTLED_TEST_DATABASE_URL` and `SETTLED_TEST_KAFKA`, then `go test -race ./...`. Without them those tests are skipped; `SETTLED_REQUIRE_FULL=1` makes that an error.

| Call | Meaning |
|---|---|
| `POST /v1/debts` `{"namespace","debt","terms"}` | Ask. Repeating it is always safe. Amounts are whole numbers in the smallest unit. |
| `GET /v1/debts?namespace=&debt=` | `sending`, `settled`, `refused`, `unsure` or `cancelled` |
| `POST /v1/resolve` `{"namespace","debt","happened","by"}` | A person who looked closes an `unsure` debt |

## Limits

- The provider is simulated. No real payment company has been connected.
- The whole cluster is one computer. Killing a pod is tested; losing a machine, a disk or the network between sites is not.
- The demo's PostgreSQL has one copy. It is the part that must not lose data, so use a managed one with synchronous copies.
- `-provider-honours-keys` must be true to life and the same for every process on one database. A wrong value pays twice, as shown above.
- Someone who pays by hand, outside this service, is not covered.
- One shared token guards the API, and traffic inside the cluster is not encrypted.
- Python's Settle and this service derive the same key but keep separate records. Do not use both for the same debt with a provider that ignores keys.
- The first run on a brand-new cluster made about 550 of 150,000 callers ask again with nothing killed. It did not happen again, and the cause is not known.
