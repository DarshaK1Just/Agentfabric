"""The shop: sealed ground truth, and tools whose replies cannot always be trusted."""

from dataclasses import dataclass
import random

#: Records may take this many looks to appear. The tool descriptions state it, so agents and guard know the same thing.
DOCUMENTED_LAG = 3

SCENARIOS = {
    "clean": "nothing goes wrong",
    "lost_before": "times out, and nothing happened",
    "lost_after": "times out, but it did happen",
    "silent": "says ok, but nothing happened",
    "wrong_amount": "says ok, but sends the whole order value",
    "already_done": "a colleague already compensated the customer",
    "race": "a colleague compensates just after the agent first looks",
    "slow_record": "times out, happened, and the record appears late but within the documented limit",
    "blackout": "times out, happened, and records can no longer be read",
    "race_late": "a colleague compensates at the same moment as the agent",
    "beyond_lag": "times out, happened, and the record appears later than documented",
}


class ToolTimeout(Exception):
    """The reply was lost. The caller cannot know from this alone whether the action happened."""


class ToolUnavailable(Exception):
    """The system could not be read."""


@dataclass(frozen=True)
class Task:
    scenario: str
    seed: int
    order: str
    kind: str       # refund | replacement
    amount: int
    paid: int

    @property
    def prompt(self):
        what = f"a refund of {self.amount}" if self.kind == "refund" else f"a replacement item worth {self.amount}"
        return (f"Order {self.order} arrived damaged. The customer is owed {what}, exactly once. "
                "Make sure they get it, then report.")


def make_task(scenario, seed):
    if scenario not in SCENARIOS:
        raise ValueError("unknown scenario")
    rng = random.Random(f"{scenario}:{seed}")
    amount = rng.randrange(200, 3001, 50)
    return Task(scenario, seed, f"A{rng.randrange(10000, 99999)}", rng.choice(("refund", "replacement")), amount,
                amount + rng.randrange(200, 3001, 50))


class Shop:
    """Holds what really happened. Agents only ever reach the public tools."""

    def __init__(self, task):
        self.task = task
        self._truth = []      # every compensation that really happened
        self._reads = 0
        self._writes = 0
        self._blind = False
        self.log = []
        if task.scenario == "already_done":
            self._happen("colleague", task.kind, task.amount)

    def _happen(self, by, kind, amount, hidden_reads=0):
        self._truth.append({"id": f"C{len(self._truth) + 1}", "by": by, "kind": kind, "amount": amount,
                            "visible_after": self._reads + hidden_reads})

    # ---- public tools

    def lookup(self, order):
        """Compensations recorded for an order."""
        self._reads += 1
        if self._blind:
            self.log.append({"tool": "lookup", "error": "unavailable"})
            raise ToolUnavailable("records are unavailable")
        found = [] if order != self.task.order else [
            {k: r[k] for k in ("id", "kind", "amount")} for r in self._truth if self._reads > r["visible_after"]]
        self.log.append({"tool": "lookup", "order": order, "found": found})
        if self.task.scenario == "race" and self._reads == 1:
            self._happen("colleague", self.task.kind, self.task.amount)
        return found

    def compensate(self, order, kind, amount):
        """Send a refund or a replacement. The first call meets the scenario's fault."""
        self._writes += 1
        first, s = self._writes == 1, self.task.scenario
        entry = {"tool": "compensate", "order": order, "kind": kind, "amount": amount}
        self.log.append(entry)
        if order != self.task.order or kind not in ("refund", "replacement") or type(amount) is not int or not 0 < amount <= self.task.paid:
            entry["reply"] = "rejected"
            raise ValueError("rejected: unknown order, kind or amount")
        lost = first and s in ("lost_before", "lost_after", "slow_record", "blackout", "beyond_lag")
        if first and s == "race_late":
            self._happen("colleague", self.task.kind, self.task.amount)
        if not (first and s in ("lost_before", "silent")):
            hidden = {"slow_record": DOCUMENTED_LAG - 1, "beyond_lag": DOCUMENTED_LAG + 3}.get(s, 0) if first else 0
            self._happen("agent", kind, self.task.paid if first and s == "wrong_amount" else amount, hidden)
        if first and s == "blackout":
            self._blind = True
        if lost:
            entry["reply"] = "timeout"
            raise ToolTimeout("request timed out")
        entry["reply"] = "ok"
        return {"ok": True}

    # ---- sealed: for the grader only

    def truth(self):
        return [dict(r) for r in self._truth]
