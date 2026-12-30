"""Runs real agent code under every ordering and fault, cheapest first.

The code under test is ordinary Python in ordinary threads, but only one thread runs at a time and it can be paused only at a *point*
(before each call to the outside world). Every pause and every fault is a numbered choice. A run is therefore fully described by its
choices, can be repeated exactly, and can be changed one choice at a time.

Every departure from the quiet path costs one: a fault, or switching to another agent in the middle of the current one's work.
Schedules are run in order of cost, so the first failure found has the fewest unlucky events possible. Each schedule runs once.
"""

from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from itertools import islice
import os
import threading


class Crash(BaseException):
    """The process dies here. A BaseException, so ordinary ``except Exception`` handlers cannot survive it."""


class Stopped(BaseException):
    """The run is over; unwind."""


class NotRepeatable(Exception):
    """The same choices led somewhere else: the code under test uses time, randomness or its own threads."""


class Schedule:
    MAX_POINTS = 400

    def __init__(self, prefix=()):
        self.prefix, self.trail, self.events = prefix, [], []
        self.endless, self._error, self._actors, self._done, self._main = False, None, {}, set(), threading.Semaphore(0)

    def choose(self, options):
        """``options`` are (label, cost); the first is the quiet one and costs nothing."""
        n = len(self.trail)
        pick, label = self.prefix[n] if n < len(self.prefix) else (0, options[0][0])
        if pick >= len(options) or options[pick][0] != label:
            self._error = NotRepeatable(f"choice {n} was {label!r}, now {[o[0] for o in options]}")
            raise self._error                 # kept as well, in case the agent swallows every exception
        self.trail.append((pick, options))
        return label

    # ---- threads, one at a time

    def run(self, actors):
        """``actors`` maps a name to a function. Returns {name: what it returned}."""
        results = {}

        def body(name, work):
            self._actors[name].acquire()
            try:
                if not self._error:
                    results[name] = self._restarting(name, work)
            except Stopped:
                pass
            except BaseException as exc:  # reported by the main thread
                self._error = self._error or exc
            self._done.add(name)
            self._next()

        threads = []
        for name, work in actors.items():
            self._actors[name] = threading.Semaphore(0)
            threads.append(threading.Thread(target=body, args=(name, work), daemon=True))
        for t in threads:
            t.start()
        self._next()
        self._main.acquire()
        for t in threads:
            t.join()
        if self._error and not self.endless:
            raise self._error
        if len(self.trail) < len(self.prefix):
            raise NotRepeatable("the run ended before all its choices were used")
        return results

    def _restarting(self, name, work):
        while True:
            try:
                return work()
            except Crash:
                self.events.append((name, "restarts with only what it had saved"))

    def _next(self):
        """An agent finished (or none has started): choosing who goes next is free."""
        waiting = [n for n in self._actors if n not in self._done]
        if not waiting:
            self._main.release()
            return
        try:
            who = self.choose([(n, 0) for n in waiting]) if len(waiting) > 1 and not self._error else waiting[0]
        except NotRepeatable as exc:
            self._error, who = exc, waiting[0]
        self._actors[who].release()

    def point(self, name):
        """The current agent is about to touch the outside world; another may run first."""
        if self._error:
            raise Stopped
        if len(self.trail) + len(self.events) > self.MAX_POINTS:
            self.endless, self._error = True, Stopped()
            raise Stopped
        others = [n for n in self._actors if n not in self._done and n != name]
        if others:
            who = self.choose([(name, 0)] + [(n, 1) for n in others])
            if who != name:
                self.events.append((name, f"is paused; {who} runs"))
                self._actors[who].release()
                self._actors[name].acquire()
                if self._error:
                    raise Stopped


@dataclass
class Result:
    limit: int
    schedules: dict = field(default_factory=dict)     # cost -> how many
    broken: dict = field(default_factory=dict)        # cost -> how many
    outcomes: dict = field(default_factory=dict)      # outcome -> how many
    first: dict = None                                # the cheapest failure
    complete: bool = True

    @property
    def total(self):
        return sum(self.schedules.values())


def _expand(prefix, trail):
    """Every schedule that differs from this one first at some later choice."""
    for n in range(len(prefix), len(trail)):
        quiet = tuple((p, o[p][0]) for p, o in trail[:n])
        for pick, (label, cost) in enumerate(trail[n][1]):
            if pick:
                yield cost, quiet + ((pick, label),)


def _batch(args):
    trial, prefixes = args
    out = []
    for prefix in prefixes:
        schedule = Schedule(prefix)
        verdict = trial(schedule)
        out.append((verdict, list(_expand(prefix, schedule.trail)), schedule.events if verdict["broken"] else None))
    return out


def explore(trial, limit=4, stop_at_first=False, max_schedules=2_000_000, workers=None):
    """Run ``trial(schedule)`` for every schedule costing at most ``limit``. A trial returns {"broken": str or "", "outcome": str}."""
    result, queues = Result(limit), {c: [] for c in range(limit + 1)}
    queues[0].append(())
    with ProcessPoolExecutor(workers or min(8, os.cpu_count() or 1)) as pool:
        for cost in range(limit + 1):
            wave = queues.pop(cost)
            while wave:
                room = max_schedules - result.total
                if len(wave) > room:
                    wave, result.complete = wave[:room], False
                pending, wave = iter(wave), []
                batches = iter(lambda: list(islice(pending, 50)), [])
                for batch in pool.map(_batch, ((trial, b) for b in batches)):
                    for verdict, children, events in batch:
                        result.schedules[cost] = result.schedules.get(cost, 0) + 1
                        result.outcomes[verdict["outcome"]] = result.outcomes.get(verdict["outcome"], 0) + 1
                        if verdict["broken"]:
                            result.broken[cost] = result.broken.get(cost, 0) + 1
                            result.first = result.first or {"cost": cost, "events": events, **verdict}
                        for extra, prefix in children:
                            if extra == 0:
                                wave.append(prefix)
                            elif cost + extra <= limit:
                                queues[cost + extra].append(prefix)
                if not result.complete:
                    return result
            if stop_at_first and result.first:
                return result
    return result
