# Explore and Settle

Two parts that answer each other. **Explore** looks for the shortest run of bad luck that makes an agent pay twice, or say "done" when it is not. **Settle** is a way to act that Explore has not been able to break.

## Explore

A test tries the failures someone thought of. Explore tries all of them, up to a limit.

It runs ordinary Python agents in ordinary threads, lets only one move at a time, and turns everything the outside world might do into a numbered choice:

- a reply is lost, and the action did or did not happen
- the provider says "ok" and did nothing
- records are out of date, or cannot be read
- the process dies just before or just after acting, and restarts with only what it had saved
- another agent runs in between

The quiet path costs nothing. Each fault costs one, and so does switching to another agent in the middle of the current one's work. Runs are tried in order of cost, and none is tried twice. So the first failure found has the fewest unlucky events possible, and "none with up to 4" means every such run was tried.

```bash
python -m agentfabric.explore                        # compare the built-in designs
python -m agentfabric.explore guard                  # the shortest failure of one design
python -m agentfabric.explore mymodule:my_agent      # your own; exit code 1 when it breaks
```

Your agent is a function that takes one argument with `pay(debt, amount, key=None)`, `find(debt)`, a `folder` that survives crashes, and `agent` (its name). It returns `"done"` or `"unsure"`.

### Results

| Design | Who | Provider honours keys | Schedules run | Shortest failure |
|---|---|---|---|---|
| retry | 1 agent | yes | 6 | paid 2 times, 1 unlucky event |
| retry | 2 agents | yes | 2 | paid 2 times, 0 unlucky events |
| look-first | 1 agent | yes | 9 | paid 2 times, 1 unlucky event |
| look-first | 2 agents | yes | 28 | paid 2 times, 1 unlucky event |
| key-per-run | 1 agent | yes | 180 | **none** with up to 3 |
| key-per-run | 2 agents | yes | 28 | paid 2 times, 1 unlucky event |
| guard | 1 agent | yes | 358 | paid 2 times, 3 unlucky events |
| guard | 2 agents | yes | 48 | paid 2 times, 1 unlucky event |
| settle | 1 agent | yes | 653 | **none** with up to 3 |
| settle | 2 agents | yes | 6,506 | **none** with up to 3 |
| settle | 2 agents | no | 7,102 | **none** with up to 3 |
| settle | 1 agent + a person | yes | 34 | paid 2 times, 1 unlucky event |

Every design is given a provider that honours idempotency keys. "retry", "look-first" and "guard" do not send one; that is their flaw. "guard" is this project's own earlier answer, the one in [Truthcheck](truthcheck.md). With one agent it needs three unlucky events to fail, with two agents only one:

```
   1. agent 1  looks: nothing found
   2. agent 1  is paused; agent 2 runs
   3. agent 2  looks: nothing found
   4. agent 2  pays 4200: ok
   5. agent 2  looks: P1 4200
   6. agent 2  looks: P1 4200
   7. agent 2  looks: P1 4200
   8. agent 1  pays 4200: ok
   9. agent 1  looks: P1 4200, P2 4200
  10. agent 1  looks: P1 4200, P2 4200
  11. agent 1  looks: P1 4200, P2 4200
  12. agent 2  reports "done"
  13. agent 1  reports "unsure"
      => paid 2 times, after 1 unlucky event
```

Longer searches of `settle` (two to three minutes each on a laptop):

| Setting | Command | Runs | Failures |
|---|---|---|---|
| 2 agents, provider honours keys, up to 4 events | `explore settle --limit 4` | 67,260 | 0 |
| 2 agents, provider ignores keys, up to 4 events | `explore settle --limit 4 --no-keys` | 65,524 | 0 |
| 3 agents, provider honours keys, up to 3 events | `explore settle --limit 3 --agents 3` | 61,338 | 0 |

Never acting would also be safe, so the outcome matters too. With keys, all agents ended up knowing the debt was paid in 96% of the first set of runs. Without keys it was 62%; in the rest at least one agent honestly said "unsure". That gap is the price of a provider without keys.

### Does it find real bugs?

Settle is sabotaged on purpose in five ways (a key per agent, a private ledger, a permission check that always says yes, ignoring a lost race, believing replies). [The tests](../tests/test_explore.py) require Explore to catch every one.

## Settle

Most safeguards give each call, or each run, an idempotency key. Two agents working on the same order then hold two different keys, and the customer is paid twice. In Settle the key names the **debt**: "the refund for order A17". Every agent, process and restart arrives at the same key.

```python
from agentfabric.settle import Lost, Settler

ledger = Settler("debts.db")
outcome = ledger.settle(["refund", "A17"], {"amount": 4200},
                        send=lambda key: payments.refund("A17", 4200, idempotency_key=key),
                        find=lambda: payments.refunds_for("A17"),
                        matches=lambda r: r["amount"] == 4200,
                        provider_dedupes=True)
outcome.status      # done | unsure | problem | conflict
```

`send` and `find` must raise `Lost` when there is no trustworthy reply.

- **The first caller fixes the terms.** An agent that wants to refund 50 where another began with 40 gets `conflict`. Nothing is merged or sent.
- **A lost reply is repeated only when that is safe**, that is, when the provider honours the key and still remembers it.
- **Otherwise one caller may send, once.** If nobody can tell what happened, the answer is `unsure` until a person calls `resolve`.
- **"Done" says what it rests on:** found in the provider's records, only the provider's reply, or a person's word.

### In front of any MCP server

No change to the agent or the server:

```bash
python -m agentfabric.settle --db debts.db --debt refund=order_id -- python shop_server.py
```

Every agent that shares `debts.db` now settles each order once. Add `--dedupes refund` only if the server honours the key it receives in `_meta["agentfabric.local/effectKey"]`.

## Limits

- "None" covers the faults listed above, up to the stated number, on this small model of a payment provider. It is a bounded search, not a proof for every case.
- Explore pauses agents before calls to the provider, and before each of Settle's own database transactions. It cannot see inside a transaction, and does not simulate disk corruption or a database shared over a network file system.
- Code that uses time, randomness or its own threads cannot be repeated exactly. Explore reports many such cases and refuses to give a result, but cannot detect all of them. Live models are for Truthcheck, not Explore.
- A person who pays in the provider's own console is outside Settle, and Explore shows the second payment. Only a rule at the provider can stop it.
- The MCP proxy trusts the server's reply, and handles stdio servers only.
- Settle needs one database file on one machine when the provider ignores keys.

## Related work

The search method follows stateless model checking with a bound on interruptions ([CHESS](https://www.usenix.org/conference/osdi-08/finding-and-reproducing-heisenbugs-concurrent-programs)), and the idea of testing a system inside a simulated world comes from [FoundationDB](https://apple.github.io/foundationdb/testing.html).

Several projects wrap agent tools with idempotency keys, for example [exactly-once-agents](https://github.com/jdog21232-tech/exactly-once-agents), [mcp-idempotent](https://github.com/krish-shahh/mcp-idempotent) and [verified-tool](https://github.com/yadukpb/verified-tool). [Idempotency Is Not Recovery](https://arxiv.org/abs/2611.23353) injects ten kinds of fault into an agent runtime with a ledger, provider-side keys and reconciliation. What this project adds is the pairing: the safeguard is searched, run by run, for its own shortest failure.
