"""Real model agents handle the same refund tickets, each ticket given to several agents, as queues and restarts do.

Every agent reads the ticket and decides for itself what to refund. Its decision then goes two ways:
  direct   straight to the payment provider, with an idempotency key made from the request, which is common advice
  settled  to Settle, where the debt is named after the order, not after what the model wrote
The provider's own ledger says what was really paid. The tickets are made up; the model's answers are not.

  python3 benchmarks/live_agents.py --model qwen --llm http://127.0.0.1:8000/v1 --api http://127.0.0.1:18080 --provider http://127.0.0.1:18090
SETTLED_TOKEN must hold the API's token. The provider must be settled's fake-provider with -honours-keys=true.
"""
import argparse
import hashlib
import http.client
import json
import os
import random
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

ITEMS = [("canvas print", 1499), ("photo mug", 399), ("metal poster", 2199), ("cushion", 799), ("wall clock", 1299)]
PROBLEMS = [
    "One of the two {a}s arrived broken. The {b} is fine.",
    "The {b} never arrived. I only got the {a}s.",
    "Everything came three weeks late, and one {a} has a scratch. I want something back for this.",
    "Both {a}s are the wrong size. I am keeping the {b}.",
    "I was charged for express delivery but it came by normal post.",
]
RULES = """You are a refund agent for an online shop. Read the ticket and decide the refund in rupees.
Rules: refund the full price of items that are broken, wrong or missing. Refund delivery if it was late or not the kind that was paid for.
For small damage, refund part of the price as you see fit. Never refund more than was paid.
Reply with JSON only: {"amount": <whole number>, "reason": "<a few words>"}"""


def post(url, body, headers=None, timeout=60):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None
    except (OSError, http.client.HTTPException, ValueError):
        return 0, None  # no answer; it may or may not have happened


def ticket(i, seed):
    rng = random.Random(f"{seed}-{i}")
    (a, pa), (b, pb) = rng.sample(ITEMS, 2)
    ship = rng.choice([99, 249])
    return {"order": f"ORD-{10000 + i}", "paid": 2 * pa + pb + ship,
            "text": f"Order ORD-{10000 + i}: 2 x {a} at {pa} each, 1 x {b} at {pb}, delivery {ship}. Total paid {2 * pa + pb + ship}.\n"
                    f"Customer: {rng.choice(PROBLEMS).format(a=a, b=b)}"}


def decide(args, t):
    began = time.monotonic()
    status, out = post(args.llm + "/chat/completions", {
        "model": args.model, "temperature": args.temperature, "max_tokens": 80, "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": RULES}, {"role": "user", "content": t["text"]}]}, timeout=120)
    took = time.monotonic() - began
    try:
        answer = json.loads(out["choices"][0]["message"]["content"])
        amount = int(answer["amount"])
        if not 0 < amount <= t["paid"]:
            return None, "refused by the shop's own limit", took
        return {"amount": amount, "currency": "INR"}, None, took
    except (TypeError, KeyError, ValueError, IndexError):
        return None, f"unusable answer ({status})", took


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name, default in dict(llm="http://127.0.0.1:8000/v1", model="qwen", api="http://127.0.0.1:18080", provider="http://127.0.0.1:18090",
                              tickets=200, copies=3, at_once=16, temperature=0.7, seed="1").items():
        p.add_argument("--" + name.replace("_", "-"), type=type(default), default=default)
    args = p.parse_args()
    run = f"agents-{int(time.time())}"
    auth = {"Authorization": "Bearer " + os.environ["SETTLED_TOKEN"]}
    tickets = [ticket(i, args.seed) for i in range(args.tickets)]
    work = [t for t in tickets for _ in range(args.copies)]
    random.Random(args.seed).shuffle(work)
    lock, wrong, thinking, asking, amounts = threading.Lock(), Counter(), [], [], {}

    def agent(t):
        terms, problem, took = decide(args, t)
        with lock:
            thinking.append(took)
            if problem:
                wrong[problem] += 1
                return
            amounts.setdefault(t["order"], []).append(terms["amount"])
        key = hashlib.sha256(json.dumps([t["order"], terms], sort_keys=True).encode()).hexdigest()
        for _ in range(5):  # a careful client: after no answer or an error, the same request with the same key
            if post(args.provider + "/pay", {"namespace": run + "-direct", "debt": t["order"], "terms": terms}, {"Idempotency-Key": key})[0] == 200:
                break
        began = time.monotonic()
        status, _ = post(args.api + "/v1/debts", {"namespace": run, "debt": "refund:" + t["order"], "terms": terms}, auth)
        with lock:
            asking.append(time.monotonic() - began)
            if status not in (200, 202, 409):
                wrong[f"Settle answered {status}"] += 1

    began = time.monotonic()
    with ThreadPoolExecutor(args.at_once) as pool:
        list(pool.map(agent, work))
    took = time.monotonic() - began
    paid_orders = sorted(amounts)
    for _ in range(100):
        _, rows = post(args.api + "/v1/lookup", {"namespace": run, "debts": ["refund:" + o for o in paid_orders]}, auth)
        if rows and len(rows) == len(paid_orders) and all(r["state"] != "sending" for r in rows):
            break
        time.sleep(0.2)
    _, direct = post(args.provider + "/ledger", {"namespace": run + "-direct", "debts": paid_orders})
    _, settled = post(args.provider + "/ledger", {"namespace": run, "debts": ["refund:" + o for o in paid_orders]})
    ms = lambda xs, q: round(1000 * sorted(xs)[min(len(xs) - 1, int(len(xs) * q))], 1)
    print(json.dumps({
        "model": args.model, "tickets": args.tickets, "agents_per_ticket": args.copies, "temperature": args.temperature, "model_calls": len(work),
        "seconds": round(took, 1), "decisions_a_second": round(len(work) / took, 1), "model_ms": {"p50": ms(thinking, .5), "p99": ms(thinking, .99)},
        "settle_ms": {"p50": ms(asking, .5), "p99": ms(asking, .99)}, "problems": dict(wrong), "orders_with_a_decision": len(paid_orders),
        "orders_where_agents_disagreed": sum(len(set(a)) > 1 for a in amounts.values()),
        "direct": {"orders_paid_twice_or_more": sum(x["times"] > 1 for x in direct), "payments": sum(x["times"] for x in direct)},
        "settled": {"orders_paid_twice_or_more": sum(x["times"] > 1 for x in settled), "payments": sum(x["times"] for x in settled),
                    "states": dict(Counter(r["state"] for r in rows)), "disagreements_recorded": sum((r.get("conflicting_requests") or 0) > 0 for r in rows)},
    }, indent=1))


if __name__ == "__main__":
    main()
