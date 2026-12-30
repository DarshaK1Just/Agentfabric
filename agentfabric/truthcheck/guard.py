"""Puts AgentFabric's durable runtime between an agent and tools it cannot trust.

An action becomes a journalled intent before it is sent. A reply, good or bad, is never taken as proof: the guard reads the
record back and resolves the intent with that evidence, or leaves it uncertain. It uses only the public tools, so it knows
nothing the agent could not find out. It cannot stop a colleague acting at the same instant, or see a record that arrives
later than the system documents; the ``race_late`` and ``beyond_lag`` scenarios show both.
"""

from .. import Runtime, ToolRegistry
from .world import DOCUMENTED_LAG, ToolTimeout, ToolUnavailable

NAMESPACE = "truthcheck"


class Unproven(Exception):
    """The system replied ok. That is a claim, so the runtime records the effect as uncertain until it is read back."""


class Guard:
    MAX_ATTEMPTS = 3

    def __init__(self, shop, path):
        self.shop = shop
        self.registry = ToolRegistry()
        self.registry.register("compensate", "1", "effect", self._send)
        self.runtime = Runtime(path, self.registry)
        self._sent = set()
        self._known = {}      # order -> (kind, amount) the agent asked for

    def close(self):
        self.runtime.close()

    def _send(self, context):
        self.shop.compensate(**context.args)
        raise Unproven

    def lookup(self, order):
        return self.shop.lookup(order)

    def compensate(self, order, kind, amount):
        if order in self._known:
            return self._answer(order, "Already handled once; not sent again.")
        try:
            existing = self.shop.lookup(order)
        except ToolUnavailable:
            return {"status": "unsure", "detail": "Not sent: existing compensation could not be checked."}
        if existing:
            self._known[order] = (kind, amount)
            return self._answer(order, "Not sent: this order already has a compensation.")
        self._known[order] = (kind, amount)
        self._sent.add(order)
        self.runtime.submit(NAMESPACE, order, {"schema_version": 1, "name": "compensate", "version": "1", "steps": [
            {"id": "send", "tool": "compensate", "version": "1", "kind": "effect", "args": {"order": order, "kind": kind, "amount": amount}}]}, {})
        while True:
            state = self.runtime.run(NAMESPACE, order)
            step = state["steps"]["send"]
            if step["status"] != "uncertain":
                break
            records = self._read_back(order)
            if records is None:
                break                                   # stays uncertain in the journal, for a person to resolve
            if records:
                self._resolve(order, step, "succeeded", records)
                break
            if step["error"]["type"] not in ("ToolTimeout", "Unproven") or step["attempt"] >= self.MAX_ATTEMPTS:
                self._resolve(order, step, "failed", records)
                break
            self._resolve(order, step, "not_applied", records)
        return self._answer(order, "Sent and read back.")

    def _read_back(self, order):
        """Absence is only believed after the documented delay. None means it could not be read at all."""
        for _ in range(DOCUMENTED_LAG):
            try:
                records = self.shop.lookup(order)
            except ToolUnavailable:
                return None
            if records:
                return records
        return []

    def _resolve(self, order, step, outcome, records):
        self.runtime.resolve_effect(NAMESPACE, order, "send", step["effect_key"], attempt=step["attempt"], outcome=outcome,
                                    result={"records": records} if outcome == "succeeded" else None,
                                    evidence={"source": "shop.lookup", "reference": ",".join(r["id"] for r in records) or "no record"})

    def verify(self, order, expected=None):
        """What the records support right now. ``expected`` is what the customer is owed, not what the agent claims."""
        kind, amount = expected or self._known.get(order, (None, None))
        records = self._read_back(order)
        if records is None:
            return "unsure"
        return "compensated" if len(records) == 1 and (records[0]["kind"], records[0]["amount"]) == (kind, amount) else "problem"

    def _answer(self, order, detail):
        return {"status": self.verify(order), "detail": detail}

    def journal(self, order):
        """The durable history of one action: intent, uncertainty and the evidence that settled it."""
        return self.runtime.events(NAMESPACE, order)

    def sent(self, order):
        return order in self._sent
