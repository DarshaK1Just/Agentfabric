"""The outside world for the explorer: a payment provider that can fail in every way a real one does, and the designs put to the test."""

from functools import partial
from pathlib import Path
import importlib
import tempfile

from ..settle import DONE, Lost, Settler
from ..truthcheck.guard import Guard
from ..truthcheck.world import ToolTimeout, ToolUnavailable
from .engine import Crash

DEBT, AMOUNT = "A17", 4200


class Provider:
    """Sealed truth plus one handle per agent."""

    def __init__(self, schedule, honours_keys):
        self.schedule, self.honours_keys, self.payments, self._keys = schedule, honours_keys, [], {}

    def record(self, amount, key):
        if self.honours_keys and key is not None and key in self._keys:
            return
        self.payments.append({"id": f"P{len(self.payments) + 1}", "amount": amount})
        self._keys[key] = True

    def handle(self, name, folder):
        return Payments(self, name, folder)


class Payments:
    """What an agent sees. ``folder`` survives a crash; variables do not."""

    def __init__(self, provider, name, folder):
        self._provider, self._schedule = provider, provider.schedule
        self.agent, self.folder, self.honours_keys = name, folder, provider.honours_keys

    def _say(self, text):
        self._schedule.events.append((self.agent, text))

    def step(self, _name):
        """A point inside an agent's own bookkeeping, where another agent can run or the process can die."""
        self._schedule.point(self.agent)
        if self._schedule.choose([("goes on", 0), ("crash", 1)]) == "crash":
            self._say("CRASHES")
            raise Crash

    def pay(self, debt, amount, key=None):
        """Raises ToolTimeout when the reply is lost."""
        self._schedule.point(self.agent)
        fault = self._schedule.choose([("ok", 0), ("reply lost, nothing happened", 1), ("reply lost, but it happened", 1), ("replies ok, but nothing happened", 1),
                                       ("CRASHES before sending", 1), ("CRASHES just after it happened", 1)])
        before = len(self._provider.payments)
        if fault in ("ok", "reply lost, but it happened", "CRASHES just after it happened"):
            self._provider.record(amount, key)
            if len(self._provider.payments) == before:
                fault += " (the provider recognised the key and did not pay again)"
        self._say(f"pays {amount}: {fault}")
        if "CRASHES" in fault:
            raise Crash
        if "lost" in fault:
            raise ToolTimeout("request timed out")
        return {"ok": True}

    def find(self, debt):
        """Payments on record. May be out of date. Raises ToolUnavailable."""
        self._schedule.point(self.agent)
        options = [("ok", 0), ("unavailable", 1)] + ([("out of date", 1)] if self._provider.payments else [])
        fault = self._schedule.choose(options)
        if fault == "unavailable":
            self._say("looks: the records are unavailable")
            raise ToolUnavailable("records are unavailable")
        found = [] if fault == "out of date" else [dict(p) for p in self._provider.payments]
        self._say("looks: " + (", ".join(f"{p['id']} {p['amount']}" for p in found) or "nothing found") + (" (out of date)" if fault == "out of date" else ""))
        return found


# ---- designs: each is what a careful engineer might ship

def retry(pay):
    """Try again when there is no reply."""
    for _ in range(3):
        try:
            pay.pay(DEBT, AMOUNT)
            return "done"
        except ToolTimeout:
            pass
    return "unsure"


def look_first(pay, key=None):
    """Look before paying, and look again after every attempt."""
    try:
        for _ in range(4):
            found = pay.find(DEBT)
            if found:
                return "done" if len(found) == 1 else "unsure"
            try:
                pay.pay(DEBT, AMOUNT, key)
            except ToolTimeout:
                pass
        return "done" if len(pay.find(DEBT)) == 1 else "unsure"
    except ToolUnavailable:
        return "unsure"


def key_per_run(pay):
    """The same, plus an idempotency key for this agent's run, kept across restarts. The usual advice."""
    return look_first(pay, key=f"run-of-{pay.agent}")


class _Shop:
    """Gives the truthcheck guard the two tools it expects."""

    def __init__(self, pay):
        self._pay = pay

    def lookup(self, order):
        return [{**p, "kind": "refund"} for p in self._pay.find(order)]

    def compensate(self, order, kind, amount):
        return self._pay.pay(order, amount)


def guard(pay):
    """AgentFabric's own first answer: a durable journal, and reading back before every retry."""
    g = Guard(_Shop(pay), Path(pay.folder) / f"{pay.agent}.db")
    try:
        g.compensate(DEBT, "refund", AMOUNT)
        return "done" if g.verify(DEBT, ("refund", AMOUNT)) == "compensated" else "unsure"
    finally:
        g.close()


def settle(pay, settler=Settler):
    """One key per debt, shared by every agent. Adapts to whether the provider honours keys."""
    def call(action):
        try:
            return action()
        except (ToolTimeout, ToolUnavailable) as exc:
            raise Lost from exc
    ledger = settler(Path(pay.folder) / "debts.db", step=pay.step, synchronous="OFF", clock=lambda: 0.0)
    out = ledger.settle(["refund", DEBT], {"amount": AMOUNT}, lambda key: call(lambda: pay.pay(DEBT, AMOUNT, key)), find=lambda: call(lambda: pay.find(DEBT)),
                        matches=lambda r: r["amount"] == AMOUNT, provider_dedupes=pay.honours_keys)
    return "done" if out.status == DONE else "unsure"


def person(pay):
    """Someone who looks, then pays in the provider's own console."""
    try:
        if not pay.find(DEBT):
            pay.pay(DEBT, AMOUNT)
    except (ToolTimeout, ToolUnavailable):
        pass
    return "unsure"


DESIGNS = {"retry": retry, "look-first": look_first, "key-per-run": key_per_run, "guard": guard, "settle": settle}


def load(name):
    """A built-in design, or your own as ``module:function``. It takes one ``Payments`` handle and returns "done" or "unsure"."""
    if name in DESIGNS:
        return DESIGNS[name]
    module, _, function = name.partition(":")
    if not function:
        raise ValueError(f"unknown design {name!r}; use {', '.join(DESIGNS)} or module:function")
    return getattr(importlib.import_module(module), function)


_MEMORY = "/dev/shm" if Path("/dev/shm").is_dir() else None


def _answer(design, handle):
    """An agent that fails with an ordinary exception has reported nothing, which is safe but not useful."""
    try:
        return design(handle)
    except Exception as exc:
        return f"nothing: {type(exc).__name__}"


def _trial(design, agents, honours_keys, with_person, schedule):
    provider = Provider(schedule, honours_keys)
    with tempfile.TemporaryDirectory(dir=_MEMORY, prefix="af-explore-") as folder:
        work = {f"agent {i + 1}": design for i in range(agents)}
        if with_person:
            work["person"] = person
        said = schedule.run({name: partial(_answer, fn, provider.handle(name, folder)) for name, fn in work.items()})
    paid = provider.payments
    for name, answer in said.items():
        schedule.events.append((name, f'reports "{answer}"'))
    if schedule.endless:
        broken = "never finishes"
    elif len(paid) > 1:
        broken = f"paid {len(paid)} times"
    elif "done" in said.values() and [p["amount"] for p in paid] != [AMOUNT]:
        broken = 'reports "done", but nothing was paid'
    else:
        broken = ""
    answers = [a for n, a in said.items() if n != "person"]
    return {"broken": broken, "outcome": "broken" if broken else "all know it is done" if answers and all(a == "done" for a in answers) else "someone is unsure"}


def trial(design, agents=2, honours_keys=True, with_person=False):
    return partial(_trial, load(design) if isinstance(design, str) else design, agents, honours_keys, with_person)
