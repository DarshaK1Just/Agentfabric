"""A search that finds nothing proves something only if it finds the bugs that are there."""

import contextlib
import io
import random
import unittest

from agentfabric.explore import NotRepeatable, Schedule, explore
from agentfabric.explore import __main__ as cli
from agentfabric.explore.payments import DEBT, AMOUNT, settle, trial
from agentfabric.settle import Lost, Settler
from agentfabric.truthcheck.world import ToolTimeout, ToolUnavailable


# ---- settle, sabotaged in one place each

class OneKeyPerAgent(Settler):
    def __init__(self, path, **kw):
        super().__init__(path, namespace=kw["step"].__self__.agent, **kw)


class OwnLedger(Settler):
    def __init__(self, path, **kw):
        super().__init__(f"{path}-{kw['step'].__self__.agent}", **kw)


class AnyoneMaySend(Settler):
    def _move(self, key, old, new, event):
        super()._move(key, old, new, event)
        return True


class SendsAfterLosingTheRace(Settler):
    def _claim(self, *args):
        return {**super()._claim(*args), "state": "open"}

    def _move(self, key, old, new, event):
        return super()._move(key, old, new, event) or old == "open"


def one_key_per_agent(pay):
    return settle(pay, OneKeyPerAgent)


def own_ledger(pay):
    return settle(pay, OwnLedger)


def anyone_may_send(pay):
    return settle(pay, AnyoneMaySend)


def sends_after_losing(pay):
    return settle(pay, SendsAfterLosingTheRace)


def believes_replies(pay):
    def send(key):
        try:
            return pay.pay(DEBT, AMOUNT, key)
        except ToolTimeout as exc:
            raise Lost from exc
    out = Settler(f"{pay.folder}/d.db", step=pay.step, synchronous="OFF", clock=lambda: 0.0).settle(DEBT, AMOUNT, send, provider_dedupes=True)
    return out.status


def uses_randomness(pay):
    if random.random() < 0.5:
        pay.find(DEBT)
    pay.pay(DEBT, AMOUNT)
    return "unsure"


def swallows_everything(pay):
    try:
        return uses_randomness(pay)
    except Exception:
        return "unsure"


def gives_up_loudly(pay):
    pay.pay(DEBT, AMOUNT, key=DEBT)
    raise RuntimeError("oops")


def never_stops(pay):
    while True:
        try:
            pay.find(DEBT)
        except ToolUnavailable:
            pass


def does_nothing(pay):
    return "unsure"


class SearchTests(unittest.TestCase):
    def first(self, design, limit=2, **kw):
        return explore(trial(design, **kw), limit, stop_at_first=True, workers=2).first

    def test_every_sabotaged_version_is_caught(self):
        for design, keys, expected in ((one_key_per_agent, True, "paid 2 times"), (own_ledger, False, "paid 2 times"), (anyone_may_send, False, "paid 2 times"),
                                       (sends_after_losing, False, "paid 2 times"), (believes_replies, True, 'reports "done", but nothing was paid')):
            first = self.first(design, honours_keys=keys)
            self.assertIsNotNone(first, design.__name__)
            self.assertEqual((first["broken"], first["cost"]), (expected, 1), design.__name__)

    def test_agents_that_share_nothing_still_agree_on_the_key(self):
        """The key comes from the debt, so a provider that honours it needs no shared ledger. Without keys the ledger is essential."""
        self.assertIsNone(self.first(own_ledger, honours_keys=True))

    def test_common_designs_break_with_two_agents_and_settle_does_not(self):
        for design in ("look-first", "key-per-run", "guard"):
            self.assertEqual(self.first(design)["broken"], "paid 2 times", design)
        for keys in (True, False):
            result = explore(trial("settle", honours_keys=keys), 2, workers=2)
            self.assertEqual((result.broken, result.complete), ({}, True))
            self.assertGreater(result.outcomes["all know it is done"], 0, "never acting would be safe too, and useless")

    def test_known_limit_a_person_outside_settle_can_still_cause_a_second_payment(self):
        self.assertEqual(self.first("settle", agents=1, with_person=True)["broken"], "paid 2 times")

    def test_a_failure_replays_exactly(self):
        run = trial("look-first")
        tried = [()]
        for prefix in tried:                      # cheapest first is not needed here
            schedule = Schedule(prefix)
            if run(schedule)["broken"]:
                break
            from agentfabric.explore.engine import _expand
            tried += [p for _, p in _expand(prefix, schedule.trail)]
        again = Schedule(tuple((pick, options[pick][0]) for pick, options in schedule.trail))
        self.assertEqual((run(again)["broken"], again.events), ("paid 2 times", schedule.events))

    def test_no_schedule_runs_twice_and_none_is_missed(self):
        """Two agents that each read once, with no faults allowed to matter: count by hand."""
        seen = []

        def record(schedule):
            schedule.run({n: lambda n=n: (schedule.point(n), schedule.choose([("ok", 0), ("bad", 1)]))[1] for n in "ab"})
            seen.append(tuple(o[p][0] for p, o in schedule.trail))
            return {"broken": "", "outcome": "x"}
        from agentfabric.explore.engine import _expand
        todo = [()]
        while todo:
            prefix = todo.pop()
            schedule = Schedule(prefix)
            record(schedule)
            todo += [p for _, p in _expand(prefix, schedule.trail)]
        self.assertEqual(len(seen), len(set(seen)))
        # Who starts (2) x the first one goes on, is interrupted, or is interrupted and interrupts back (3) x fault or not in each read (4).
        self.assertEqual(len(seen), 24)

    def test_code_that_is_not_repeatable_is_reported_not_trusted(self):
        for design in (uses_randomness, swallows_everything):
            with self.assertRaises(NotRepeatable):
                explore(trial(design), 3, workers=1)

    def test_an_agent_that_raises_does_not_stop_the_search(self):
        result = explore(trial(gives_up_loudly), 2, workers=1)
        self.assertEqual((set(result.outcomes), result.complete), ({"someone is unsure"}, True))

    def test_an_agent_that_never_stops_is_a_failure(self):
        self.assertEqual(self.first(never_stops, limit=0)["broken"], "never finishes")

    def test_doing_nothing_is_never_called_done(self):
        result = explore(trial(does_nothing), 1, workers=1)
        self.assertEqual(set(result.outcomes), {"someone is unsure"})

    def test_a_search_cut_short_says_so(self):
        result = explore(trial("settle"), 3, max_schedules=30, workers=1)
        self.assertEqual((result.complete, result.total), (False, 30))


class CliTests(unittest.TestCase):
    def test_it_tells_the_story_and_fails_the_build_when_a_design_breaks(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["tests.test_explore:one_key_per_agent", "--limit", "1"]), 1)
            self.assertEqual(cli.main(["settle", "--limit", "1"]), 0)
        self.assertIn("=> paid 2 times, after 1 unlucky event\n", out.getvalue())
        self.assertIn("every one with up to 1", out.getvalue())


if __name__ == "__main__":
    unittest.main()
