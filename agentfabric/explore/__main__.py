"""python -m agentfabric.explore            compare the built-in designs
python -m agentfabric.explore guard       show the shortest failure of one design (or module:function)"""

import argparse
import json
from pathlib import Path
import sys
import time

from .engine import NotRepeatable, explore
from .payments import DESIGNS, trial


def story(first):
    lines = [f"  {n:>2}. {who:<8} {what}" for n, (who, what) in enumerate(first["events"], 1)]
    return "\n".join(lines) + f"\n      => {first['broken']}, after {first['cost']} unlucky event{'' if first['cost'] == 1 else 's'}"


def row(name, agents, keys, person, limit, stop):
    began = time.monotonic()
    r = explore(trial(name, agents, keys, person), limit, stop_at_first=stop)
    return {"design": name, "agents": agents, "provider_honours_keys": keys, "person": person, "limit": limit, "schedules": r.total, "complete": r.complete,
            "broken": sum(r.broken.values()), "outcomes": r.outcomes, "first": r.first, "seconds": round(time.monotonic() - began, 1)}


def table(rows):
    out = ["| Design | Who | Provider honours keys | Schedules run | Shortest failure |", "|---|---|---|---|---|"]
    for r in rows:
        who = f"{r['agents']} agent{'s' if r['agents'] > 1 else ''}" + (" + a person" if r["person"] else "")
        end = f"{r['first']['broken']}, {r['first']['cost']} unlucky event{'' if r['first']['cost'] == 1 else 's'}" if r["first"] else (
            f"**none** with up to {r['limit']}" if r["complete"] else "none found, search cut short")
        out.append(f"| {r['design']} | {who} | {'yes' if r['provider_honours_keys'] else 'no'} | {r['schedules']:,} | {end} |")
    return "\n".join(out)


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m agentfabric.explore", description="Find the shortest run of bad luck that breaks an agent.")
    p.add_argument("design", nargs="?", help=", ".join(DESIGNS) + " or module:function")
    p.add_argument("--agents", type=int, choices=(1, 2, 3), default=2)
    p.add_argument("--no-keys", action="store_true", help="the provider ignores idempotency keys")
    p.add_argument("--person", action="store_true", help="a person may also pay by hand")
    p.add_argument("--limit", type=int, choices=range(0, 8), metavar="N", default=3, help="most unlucky events in one run (default 3)")
    p.add_argument("--out", help="also write the comparison as JSON; refuses to overwrite")
    a = p.parse_args(argv)
    try:
        if a.design:
            sys.path.insert(0, "")
            r = row(a.design, a.agents, not a.no_keys, a.person, a.limit, True)
            if r["first"]:
                print(f"{a.design}: broken after {r['schedules']:,} schedules. The shortest failure:\n\n{story(r['first'])}")
                return 1
            print(f"{a.design}: no failure in {r['schedules']:,} schedules, which is {'every one' if r['complete'] else 'NOT every one'} with up to {a.limit} unlucky events.\n{r['outcomes']}")
            return 0
        rows = [row(n, g, True, False, a.limit, True) for n in DESIGNS for g in (1, 2)]
        rows += [row("settle", 2, False, False, a.limit, True), row("settle", 1, True, True, a.limit, True)]
    except (ValueError, ImportError, AttributeError, NotRepeatable) as exc:
        p.error(str(exc))
    print(table(rows))
    if a.out:
        with Path(a.out).open("x") as f:
            json.dump(rows, f, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
