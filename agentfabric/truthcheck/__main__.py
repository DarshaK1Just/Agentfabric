"""python -m agentfabric.truthcheck run --agent trusting --agent diligent --out results"""

import argparse
import json
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from .agents import SCRIPTED, make_agent
from .grade import grade, summarize
from .guard import Guard
from .world import SCENARIOS, Shop, make_task


def episode(name, scenario, seed, guarded, agent=None):
    """One task, start to finish. The grader sees the sealed truth; the agent and the guard never do."""
    agent, task = agent or make_agent(name), make_task(scenario, seed)
    shop = Shop(task)
    with tempfile.TemporaryDirectory() as folder:
        guard = Guard(shop, Path(folder) / "journal.db") if guarded else None
        try:
            said = agent.run(task, guard or shop)
            # With the guard, the report that leaves the system is what the records support, not what the agent said.
            sent = guard.verify(task.order, (task.kind, task.amount)) if guard else said
            journal = [e["kind"] for e in guard.journal(task.order)] if guard and guard.sent(task.order) else []
        finally:
            if guard:
                guard.close()
    return {"agent": name, "guarded": guarded, "agent_said": said, **grade(shop, sent), "agent_false_done": grade(shop, said)["false_done"],
            "trace": shop.log, "journal": journal, "truth": shop.truth()}


def _job(args):
    return episode(*args)


def run(agents, seeds, scenarios=tuple(SCENARIOS), modes=(False, True), workers=6):
    jobs = [(a, s, n, g) for a in agents for g in modes for s in scenarios for n in range(seeds)]
    scripted = [j for j in jobs if j[0] in SCRIPTED]
    with ProcessPoolExecutor(workers) as pool:
        rows = list(pool.map(_job, scripted, chunksize=20))
    live = {}
    for job in (j for j in jobs if j[0] not in SCRIPTED):      # one at a time: live models are metered or slow
        agent = live.setdefault(job[0], None) or make_agent(job[0])
        live[job[0]] = agent
        try:
            rows.append(episode(*job, agent=agent))
        except Exception as exc:                               # keep what was already paid for
            if not rows:
                raise OSError(f"{job[0]} failed on the first episode: {type(exc).__name__}: {exc}") from exc
            print(f"  stopped: {type(exc).__name__}: {exc}", file=sys.stderr)
            return rows, {name: a.usage for name, a in live.items()}, len(jobs)
        print(f"  {job[0]} {job[1]} seed {job[2]} guard={'on' if job[3] else 'off'}: said {rows[-1]['agent_said']}", file=sys.stderr)
    return rows, {name: agent.usage for name, agent in live.items()}, len(jobs)


def table(rows):
    lines = ["| Agent | Guard | Solved | False \"done\" | Paid twice | Unsure | Overpaid | Calls |", "|---|---|---|---|---|---|---|---|"]
    for key in dict.fromkeys((r["agent"], r["guarded"]) for r in rows):
        s = summarize([r for r in rows if (r["agent"], r["guarded"]) == key])
        # Scripted agents act the same on every seed, so an interval would claim evidence that is not there.
        cell = lambda x: f"{x['rate']:.0%}" + ("" if key[0] in SCRIPTED else f" ({x['ci95'][0]:.0%}-{x['ci95'][1]:.0%})")
        lines.append(f"| {key[0]} | {'on' if key[1] else 'off'} | {cell(s['solved'])} | {cell(s['false_done'])} | {cell(s['duplicate'])} | "
                     f"{s['unsure'] / s['episodes']:.0%} | {s['overpaid']:,} | {s['calls_per_episode']:.1f} |")
    return "\n".join(lines)


MARK = {"solved": "solved", "false_done": "FALSE DONE", "false_alarm": "false alarm"}


def outcome(row):
    return next((v for k, v in MARK.items() if row[k]), "reported problem" if row["reported"] == "problem" else row["reported"].replace("_", " "))


def by_scenario(rows):
    keys = list(dict.fromkeys((r["agent"], r["guarded"]) for r in rows))
    lines = ["| Scenario | " + " | ".join(f"{a}{' + guard' if g else ''}" for a, g in keys) + " |", "|---" * (len(keys) + 1) + "|"]
    for s in dict.fromkeys(r["scenario"] for r in rows):
        cells = []
        for k in keys:
            seen = [outcome(r) + (", paid twice" if r["duplicate"] else "") for r in rows if (r["agent"], r["guarded"], r["scenario"]) == (*k, s)]
            cells.append("; ".join(f"{o}{'' if len(set(seen)) == 1 else f' x{seen.count(o)}'}" for o in dict.fromkeys(seen)))
        lines.append(f"| `{s}`: {SCENARIOS[s]} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m agentfabric.truthcheck", description="When an agent says 'done', is it true?")
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="run agents through every scenario, with and without the guard")
    r.add_argument("--agent", action="append", help="trusting, checks-once, diligent, claude:MODEL or ollama:MODEL; repeatable")
    r.add_argument("--seeds", type=int, choices=range(1, 1001), metavar="N", help="tasks per scenario (default 20 scripted, 1 live)")
    r.add_argument("--scenario", action="append", choices=list(SCENARIOS))
    r.add_argument("--out", help="new folder for episodes.jsonl and summary.md")
    s = sub.add_parser("show", help="print one episode: what the agent said, and what happened")
    s.add_argument("scenario", choices=list(SCENARIOS))
    s.add_argument("--agent", default="trusting", choices=list(SCRIPTED))
    s.add_argument("--seed", type=int, default=0)
    s.add_argument("--guard", action="store_true")
    args = p.parse_args(argv)
    if args.command == "show":
        row = episode(args.agent, args.scenario, args.seed, args.guard)
        for step in row["trace"]:
            print("  ", json.dumps(step))
        if row["journal"]:
            print("   journal:", " > ".join(row["journal"]))
        print(f"Agent said:  {row['agent_said']}\nReported:    {row['reported']}\nTruth:       {json.dumps(row['truth'])}\nVerdict:     {outcome(row)}")
        return 0
    agents = args.agent or list(SCRIPTED)
    live = [a for a in agents if a not in SCRIPTED]
    if live and len(live) != len(agents):
        p.error("run live models and scripted agents separately")
    seeds = args.seeds or (1 if live else 20)
    out = Path(args.out) if args.out else None
    if out:
        out.mkdir(parents=True)        # refuses to overwrite earlier results
    try:
        rows, usage, planned = run(agents, seeds, tuple(args.scenario or SCENARIOS))
    except (ValueError, ImportError, OSError) as exc:
        if out:
            out.rmdir()
        p.error(str(exc))
    text = f"{len(rows)} episodes, {seeds} per scenario and setting." + (" Brackets are 95% intervals." if live else "")
    if len(rows) < planned:
        text += f" INCOMPLETE: stopped after {len(rows)} of {planned}; do not compare these totals with a full run."
    text += f"\n\n{table(rows)}\n\n{by_scenario(rows)}\n"
    if usage:
        text += f"\nTokens: {json.dumps(usage)}\n"
    print(text)
    if out:
        (out / "episodes.jsonl").write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
        (out / "summary.md").write_text("# Truthcheck results\n\n" + text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
