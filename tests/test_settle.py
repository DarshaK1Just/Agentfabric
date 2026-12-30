"""Settle on its own, between real processes, and in front of a real MCP-shaped server."""

import json
from multiprocessing import get_context
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agentfabric.settle import Lost, Refused, Settler

ROOT = Path(__file__).resolve().parent.parent


def _race(path, ledger, barrier):
    def send(key):
        with open(ledger, "a") as f:
            f.write(key + "\n")
        return {"ok": True}
    barrier.wait()
    Settler(path).settle(["refund", "A1"], {"amount": 5}, send)


class SettleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder, self.now, self.sent = Path(folder.name), 1000.0, []
        self.settler = Settler(self.folder / "d.db", clock=lambda: self.now)

    def send(self, key):
        self.sent.append(key)
        return {"id": len(self.sent)}

    def lose(self, key):
        self.sent.append(key)
        raise Lost

    def test_a_second_caller_gets_the_first_result(self):
        first = self.settler.settle("d", {"amount": 5}, self.send)
        second = Settler(self.folder / "d.db").settle("d", {"amount": 5}, self.send)
        self.assertEqual((first.status, second.status, second.record, len(self.sent)), ("done", "done", {"id": 1}, 1))
        self.assertEqual([e for e, _ in self.settler.history("d")], ["claimed", "sending", "settled"])

    def test_other_terms_are_refused_before_and_after_settling(self):
        self.settler.settle("d", {"amount": 5}, self.lose)
        self.assertEqual(self.settler.settle("d", {"amount": 6}, self.send).status, "conflict")
        self.settler.resolve("d", True, "sam")
        self.assertEqual((self.settler.settle("d", {"amount": 6}, self.send).status, len(self.sent)), ("conflict", 1))

    def test_a_lost_reply_is_sent_again_only_when_the_provider_honours_keys(self):
        self.assertEqual((self.settler.settle("no", 1, self.lose).status, len(self.sent)), ("unsure", 1))
        self.assertEqual((self.settler.settle("no", 1, self.send).status, len(self.sent)), ("unsure", 1))
        self.sent.clear()
        self.settler.settle("yes", 1, self.lose, provider_dedupes=True)
        self.assertEqual((len(self.sent), len(set(self.sent))), (4, 1))

    def test_a_key_is_not_reused_after_the_provider_has_forgotten_it(self):
        self.settler.settle("d", 1, self.lose, provider_dedupes=True, keeps_keys_for=60)
        self.sent.clear()
        self.now += 61
        self.assertEqual((self.settler.settle("d", 1, self.send, provider_dedupes=True, keeps_keys_for=60).status, self.sent), ("unsure", []))

    def test_a_person_can_resolve_what_no_program_can_know(self):
        self.settler.settle("d", 1, self.lose)
        self.settler.resolve("d", False, "sam")
        self.assertEqual((self.settler.settle("d", 1, self.send).status, len(self.sent)), ("done", 2))
        for bad in (("d", True, "sam"), ("nothing", True, "sam"), ("d", True, " ")):
            with self.assertRaises(ValueError):
                self.settler.resolve(*bad)

    def test_a_certain_refusal_leaves_the_debt_open(self):
        def refuse(key):
            raise Refused("closed account")
        self.assertEqual(self.settler.settle("d", 1, refuse).status, "problem")
        self.assertEqual(self.settler.settle("d", 1, self.send).status, "done")

    def test_a_record_with_the_wrong_amount_or_two_records_is_a_problem_not_done(self):
        for records in ([{"amount": 9}], [{"amount": 1}, {"amount": 1}]):
            out = self.settler.settle(["d", len(records)], 1, self.send, find=lambda: records, matches=lambda r: r["amount"] == 1)
            self.assertEqual((out.status, self.sent), ("problem", []))

    def test_an_unexpected_error_in_send_never_reopens_the_debt(self):
        with self.assertRaises(ZeroDivisionError):
            self.settler.settle("d", 1, lambda key: 1 / 0)
        self.assertEqual((self.settler.settle("d", 1, self.send).status, self.sent), ("unsure", []))

    def test_eight_real_processes_send_once(self):
        context = get_context("spawn")
        barrier, ledger = context.Barrier(8), self.folder / "ledger"
        workers = [context.Process(target=_race, args=(self.folder / "race.db", ledger, barrier)) for _ in range(8)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(30)
        self.assertEqual([w.exitcode for w in workers], [0] * 8)
        self.assertEqual(len(ledger.read_text().splitlines()), 1)


class ProxyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.ledger = self.folder / "ledger"

    def start(self, mode="ok", *flags):
        return subprocess.Popen([sys.executable, "-m", "agentfabric.settle", "--db", str(self.folder / "d.db"), "--debt", "refund=order", "--timeout", "1", *flags,
                                 "--", sys.executable, str(ROOT / "tests" / "effect_peer.py"), str(self.ledger), mode],
                                cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def talk(self, process, *messages, raw=None):
        lines = [raw] if raw else [json.dumps({"jsonrpc": "2.0", **m}) for m in messages]
        out, _ = process.communicate("\n".join(lines) + "\n", timeout=30)
        return {r["id"]: r for r in map(json.loads, out.splitlines())}

    def refund(self, n, order="A1", amount=5):
        return {"id": n, "method": "tools/call", "params": {"name": "refund", "arguments": {"order": order, "amount": amount}}}

    def paid(self):
        return self.ledger.read_text().splitlines() if self.ledger.exists() else []

    def test_two_agents_with_their_own_servers_refund_once(self):
        agents = [self.start(), self.start()]
        for a in agents:
            a.stdin.write(json.dumps({"jsonrpc": "2.0", **self.refund(1)}) + "\n")
            a.stdin.flush()
        for a in agents:
            a.communicate(timeout=30)
        self.assertEqual(len(self.paid()), 1)
        later = self.talk(self.start(), self.refund(7), self.refund(8, order="A2"))
        self.assertIn("nothing was sent", later[7]["result"]["content"][-1]["text"])
        self.assertEqual(len(self.paid()), 2)

    def test_everything_else_passes_through(self):
        replies = self.talk(self.start(), {"id": "x", "method": "initialize", "params": {}}, {"method": "notifications/initialized"},
                            {"id": 2, "method": "tools/call", "params": {"name": "lookup", "arguments": {}}})
        self.assertEqual((replies["x"]["result"], replies[2]["result"]["content"][0]["text"]), ({"echo": "initialize"}, "looked"))

    def test_a_server_that_dies_after_acting_is_unsure_and_never_repeated(self):
        for mode in ("die", "ok"):
            result = self.talk(self.start(mode), self.refund(1))[1]["result"]
            self.assertTrue(result["isError"] and result["content"][0]["text"].startswith("UNSURE"), result)
        self.assertEqual(len(self.paid()), 1)

    def test_an_error_after_acting_is_not_taken_as_proof_that_nothing_happened(self):
        self.assertIn("UNSURE", self.talk(self.start("error-after"), self.refund(1))[1]["result"]["content"][0]["text"])
        self.talk(self.start(), self.refund(1))
        self.assertEqual(len(self.paid()), 1)

    def test_a_server_that_honours_the_key_recovers_from_a_lost_reply(self):
        result = self.talk(self.start("dedupe-lose-first", "--dedupes", "refund"), self.refund(1))[1]["result"]
        self.assertEqual((result["content"][0]["text"], len(self.paid())), ("refunded", 1))

    def test_a_rejected_call_can_be_corrected(self):
        self.assertIn("REFUSED", self.talk(self.start("reject"), self.refund(1))[1]["result"]["content"][0]["text"])
        self.assertEqual(self.talk(self.start(), self.refund(1))[1]["result"]["content"][0]["text"], "refunded")

    def test_missing_names_other_terms_and_batches_never_reach_the_server(self):
        replies = self.talk(self.start(), {"id": 1, "method": "tools/call", "params": {"name": "refund", "arguments": {"amount": 5}}})
        self.assertIn("missing order", replies[1]["result"]["content"][0]["text"])
        self.assertEqual(self.talk(self.start(), raw=json.dumps([{"jsonrpc": "2.0", **self.refund(1)}]))[None]["error"]["code"], -32600)
        self.assertEqual(self.paid(), [])
        self.talk(self.start(), self.refund(1))
        self.assertIn("NOT SENT", self.talk(self.start(), self.refund(2, amount=6))[2]["result"]["content"][0]["text"])
        self.assertEqual(len(self.paid()), 1)


if __name__ == "__main__":
    unittest.main()
