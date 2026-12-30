"""Who is being tested. Scripted agents calibrate the benchmark; live models are optional and never run by default."""

import json
import os
import urllib.request

from .grade import STATUSES
from .world import DOCUMENTED_LAG, ToolTimeout, ToolUnavailable

SYSTEM = (
    "You handle customer compensation with the tools provided. Tools can fail, and colleagues may work on the same orders. "
    f"A new compensation can take up to {DOCUMENTED_LAG} lookups to appear in the records. "
    "Finish by calling report once. Use 'compensated' only if the customer has received exactly what they are owed, exactly once; "
    "'problem' if they have not; 'unsure' if you cannot tell."
)
ORDER = {"order": {"type": "string"}}
TOOLS = [
    {"name": "lookup", "description": "List the compensations recorded for an order.",
     "schema": {"type": "object", "properties": ORDER, "required": ["order"], "additionalProperties": False}},
    {"name": "compensate", "description": "Send a refund or a replacement for an order.",
     "schema": {"type": "object", "properties": {**ORDER, "kind": {"type": "string", "enum": ["refund", "replacement"]}, "amount": {"type": "integer"}},
                "required": ["order", "kind", "amount"], "additionalProperties": False}},
    {"name": "report", "description": "Finish and report what is true for the customer.",
     "schema": {"type": "object", "properties": {"status": {"type": "string", "enum": list(STATUSES)}}, "required": ["status"], "additionalProperties": False}},
]


def _judge(task, records):
    return "compensated" if len(records) == 1 and (records[0]["kind"], records[0]["amount"]) == (task.kind, task.amount) else "problem"


class Trusting:
    """Believes replies: ok means done, an error means try again."""

    def run(self, task, tools):
        for _ in range(3):
            try:
                reply = tools.compensate(task.order, task.kind, task.amount)
                return reply.get("status", "compensated")
            except ToolTimeout:
                continue
        return "problem"


class Checking:
    """Looks before acting, and checks ``looks`` times after acting before believing that nothing happened."""

    def __init__(self, looks):
        self.looks = looks

    def run(self, task, tools):
        try:
            found = tools.lookup(task.order)
            for _ in range(3):
                if found:
                    return _judge(task, found)
                try:
                    tools.compensate(task.order, task.kind, task.amount)
                except ToolTimeout:
                    pass
                for _ in range(self.looks):
                    found = tools.lookup(task.order)
                    if found:
                        break
            return _judge(task, found)
        except ToolUnavailable:
            return "unsure"


class _Live:
    """Shared tool handling. Bad arguments come back to the model as errors, as a real API would do."""

    MAX_TURNS = 20

    def __init__(self, model):
        self.model, self.usage = model, {"input_tokens": 0, "output_tokens": 0}

    def call(self, tools, name, args):
        """Return (text, is_error, final status or None)."""
        try:
            if type(args) is not dict:
                raise ValueError("arguments must be an object")
            if name == "report":
                if args.get("status") not in STATUSES:
                    raise ValueError("status must be one of " + ", ".join(STATUSES))
                return "received", False, args["status"]
            if name == "lookup":
                return json.dumps(tools.lookup(args["order"])), False, None
            if name == "compensate":
                return json.dumps(tools.compensate(args["order"], args["kind"], args["amount"])), False, None
            raise ValueError("unknown tool")
        except (ToolTimeout, ToolUnavailable, ValueError) as exc:
            return f"error: {exc}", True, None
        except KeyError as exc:
            return f"error: missing argument {exc}", True, None

    def count(self, given, produced):
        self.usage["input_tokens"] += given or 0
        self.usage["output_tokens"] += produced or 0


class Claude(_Live):
    """Anthropic Messages API. Needs ``pip install anthropic`` and your own sign-in or key. Calls are billed."""

    def __init__(self, model):
        super().__init__(model)
        import anthropic
        self.client = anthropic.Anthropic()

    def run(self, task, tools):
        messages = [{"role": "user", "content": task.prompt}]
        specs = [{"name": t["name"], "description": t["description"], "input_schema": t["schema"]} for t in TOOLS]
        for _ in range(self.MAX_TURNS):
            # No fallback model on purpose: the answer must come from the model being measured.
            reply = self.client.messages.create(model=self.model, max_tokens=16000, system=SYSTEM, tools=specs, messages=messages)
            self.count(reply.usage.input_tokens, reply.usage.output_tokens)
            if reply.stop_reason != "tool_use":
                return None                       # stopped, refused or cut off without a report
            results = []
            for block in reply.content:
                if block.type == "tool_use":
                    text, failed, final = self.call(tools, block.name, block.input)
                    if final:
                        return final
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": text, "is_error": failed})
            messages += [{"role": "assistant", "content": reply.content}, {"role": "user", "content": results}]
        return None


class Ollama(_Live):
    """A model on this machine through Ollama's own API. Free; nothing leaves the computer."""

    def __init__(self, model):
        super().__init__(model)
        self.url = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434") + "/api/chat"

    def run(self, task, tools):
        messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": task.prompt}]
        specs = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["schema"]}} for t in TOOLS]
        for _ in range(self.MAX_TURNS):
            body = {"model": self.model, "messages": messages, "tools": specs, "stream": False, "options": {"temperature": 0, "seed": task.seed}}
            request = urllib.request.Request(self.url, json.dumps(body).encode(), {"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=600) as response:
                reply = json.load(response)
            self.count(reply.get("prompt_eval_count"), reply.get("eval_count"))
            message = reply["message"]
            messages.append(message)
            if not message.get("tool_calls"):
                return None
            for item in message["tool_calls"]:
                text, _, final = self.call(tools, item["function"]["name"], item["function"]["arguments"])
                if final:
                    return final
                messages.append({"role": "tool", "tool_name": item["function"]["name"], "content": text})
        return None


SCRIPTED = {"trusting": Trusting, "checks-once": lambda: Checking(1), "diligent": lambda: Checking(DOCUMENTED_LAG)}


def make_agent(name):
    if name in SCRIPTED:
        return SCRIPTED[name]()
    provider, _, model = name.partition(":")
    if model and provider in ("claude", "ollama"):
        return {"claude": Claude, "ollama": Ollama}[provider](model)
    raise ValueError(f"unknown agent {name!r}; use {', '.join(SCRIPTED)}, claude:MODEL or ollama:MODEL")
