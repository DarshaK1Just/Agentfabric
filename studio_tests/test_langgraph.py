"""The LangGraph adapter against real LangGraph, and the independent example agent through the whole assurance flow."""
import os
import tempfile
import unittest
from typing import TypedDict

from .helpers import StudioCase, langgraph_required


class FakeClient:
    """Captures what the SDK would send, so the adapter is tested without a network."""

    def __init__(self, fail=False):
        self.events, self.fail = [], fail

    def execution(self, external_id, *, agent, revision=None):
        from agentfabric.sdk import Execution
        return Execution(self, external_id, agent, revision)

    def submit(self, event):
        if self.fail:
            raise RuntimeError("telemetry down")
        self.events.append(event)


def kinds(client, execution=None):
    return [e["kind"] for e in client.events if execution is None or e["execution_id"] == execution]


@langgraph_required
class AdapterTests(unittest.TestCase):
    def graph(self, tool_fn, *, two=False):
        from langchain_core.tools import tool
        from langgraph.graph import END, START, StateGraph

        class S(TypedDict, total=False):
            n: int
            out: str

        from langchain_core.tools import StructuredTool
        name = tool_fn.__name__ if tool_fn.__name__ != "<lambda>" else "fn"
        wrapped = StructuredTool.from_function(func=tool_fn, name=name, description="test tool")

        def first(state, config):
            return {"out": str(wrapped.invoke({"n": state["n"]}, config))}

        g = StateGraph(S)
        g.add_node("first", first)
        g.add_edge(START, "first")
        if two:
            g.add_node("second", lambda state, config: {"out": str(wrapped.invoke({"n": 2}, config))})
            g.add_edge("first", "second")
            g.add_edge("second", END)
        else:
            g.add_edge("first", END)
        return g.compile()

    def handler(self, client, **kw):
        from agentfabric.integrations.langgraph import AgentFabricCallbackHandler
        return AgentFabricCallbackHandler(client, agent="lg-agent", revision="rev-9", **kw)

    def test_a_graph_run_becomes_one_execution_with_tool_events(self):
        def double(n: int) -> int:
            """Double a number."""
            return n * 2

        client = FakeClient()
        out = self.graph(double, two=True).invoke({"n": 1}, config={"callbacks": [self.handler(client)]})
        self.assertEqual(out["out"], "4")
        self.assertEqual(kinds(client), ["execution_started", "tool_call", "tool_result", "tool_call", "tool_result", "execution_finished"])
        self.assertEqual(len({e["execution_id"] for e in client.events}), 1)
        call = next(e for e in client.events if e["kind"] == "tool_call")
        self.assertEqual((call["payload"]["tool"], call["payload"]["args"], call["revision"], call["agent"]), ("double", {"n": 1}, "rev-9", "lg-agent"))
        result = next(e for e in client.events if e["kind"] == "tool_result")
        self.assertEqual((result["payload"]["tool"], result["payload"]["result"]), ("double", 2))
        done = client.events[-1]["payload"]
        self.assertEqual((done["status"], done["output"]["out"]), ("succeeded", "4"))
        self.assertEqual([e["event_id"] for e in client.events], sorted({e["event_id"] for e in client.events}, key=lambda x: int(x.split(":")[-1])))

    def test_each_invocation_is_its_own_execution(self):
        client = FakeClient()
        graph, handler = self.graph(lambda n: n, two=False), self.handler(client)
        for _ in range(2):
            graph.invoke({"n": 1}, config={"callbacks": [handler]})
        self.assertEqual(len({e["execution_id"] for e in client.events}), 2)
        self.assertEqual(kinds(client).count("execution_finished"), 2)

    def test_a_failing_tool_is_recorded_and_the_agent_still_fails_normally(self):
        def explode(n: int) -> int:
            """Always fails."""
            raise ValueError("cannot refund an order that is still processing")

        client = FakeClient()
        with self.assertRaises(ValueError):
            self.graph(explode).invoke({"n": 1}, config={"callbacks": [self.handler(client)]})
        self.assertIn("error", kinds(client))
        err = next(e for e in client.events if e["kind"] == "error")
        self.assertEqual(err["payload"]["type"], "ValueError")
        self.assertIn("still processing", err["payload"]["message"])
        self.assertEqual(client.events[-1]["payload"]["status"], "failed")
        self.assertEqual(kinds(client).count("execution_finished"), 1)

    def test_telemetry_failure_never_breaks_the_agent(self):
        handler = self.handler(FakeClient(fail=True))
        out = self.graph(lambda n: n + 1).invoke({"n": 1}, config={"callbacks": [handler]})
        self.assertEqual(out["out"], "2")
        self.assertGreater(handler.dropped, 0)

    def test_output_capture_can_be_disabled_and_large_values_are_bounded(self):
        client = FakeClient()
        self.graph(lambda n: "x" * 50000).invoke({"n": 1}, config={"callbacks": [self.handler(client, capture_output=False)]})
        self.assertNotIn("output", client.events[-1]["payload"])
        result = next(e for e in client.events if e["kind"] == "tool_result")["payload"]["result"]
        self.assertLess(len(result), 8100)

    def test_approvals_can_be_attached_to_the_running_execution(self):
        from langchain_core.tools import tool
        from langgraph.graph import END, START, StateGraph
        client = FakeClient()
        handler = self.handler(client)

        class S(TypedDict, total=False):
            out: str

        @tool
        def issue_refund(n: int) -> int:
            """Refund."""
            return n

        def node(state, config):
            handler.execution_for_run(config["callbacks"].parent_run_id).approval("issue_refund", True, "manager")
            return {"out": str(issue_refund.invoke({"n": 1}, config))}

        g = StateGraph(S)
        g.add_node("n", node)
        g.add_edge(START, "n")
        g.add_edge("n", END)
        g.compile().invoke({}, config={"callbacks": [handler]})
        order = kinds(client)
        self.assertLess(order.index("approval"), order.index("tool_call"))


@langgraph_required
class ExampleAgentThroughAssuranceTests(StudioCase):
    """The independently written agent -> Studio ingest -> contract with provider verification -> release gate."""
    shared_provider_credentials = True

    def build_providers(self):
        from agentfabric.studio.provider_adapters import LedgerProvider
        self.ledger = os.path.join(self.data_dir, "payments.db")
        # the example's payments service creates the ledger on first use; make it exist for status checks
        from examples.langgraph_refund_agent import PaymentsService
        PaymentsService(self.ledger).close()
        return {"payments": LedgerProvider(self.ledger)}

    def run_agent(self, revision, *, buggy, degraded, token, n=1):
        from agentfabric.integrations.langgraph import AgentFabricCallbackHandler
        from examples.langgraph_refund_agent import PaymentsService, build_agent
        client = FakeClient()
        handler = AgentFabricCallbackHandler(client, agent="lg-refund", revision=revision)
        service = PaymentsService(self.ledger, degraded=degraded)
        try:
            agent = build_agent(service.url, buggy=buggy)
            for i in range(n):
                agent.invoke({"order_id": f"order-{revision}-{i}", "amount": 4200}, config={"callbacks": [handler]})
        finally:
            service.close()
        r = self.post("/v1/ingest/events", {"events": client.events}, key=token)
        self.assertEqual(r.status_code, 200, r.text)

    def test_buggy_revision_is_blocked_and_fixed_revision_passes(self):
        token = self.post("/v1/connections", {"kind": "python_sdk", "name": "lg"}).json()["ingest_token"]
        spec = {"contract_version": 1, "assertions": [
            {"id": "tried-refund", "type": "tool_called", "tool": "issue_refund", "min": 1, "max": 1},
            {"id": "provider-has-refund", "type": "receipt", "provider": "payments", "object": "effect", "id_path": "output.refund_id",
             "checks": [{"path": "amount", "op": "eq", "value": {"ref": "args.issue_refund.amount"}}]}]}
        contract = self.post("/v1/contracts", {"name": "lg-refund", "spec": spec}).json()
        self.post("/v1/suites", {"name": "lg-release", "spec": {"contracts": [contract["id"]], "thresholds": {"min_trials": 3}}})
        for rev in ("lg-bad", "lg-good"):
            self.post("/v1/agent-versions", {"agent": "lg-refund", "revision": rev})
        # Degraded payments: the buggy agent still claims success. The fixed agent runs against a healthy service.
        self.run_agent("lg-bad", buggy=True, degraded=True, token=token, n=3)
        self.run_agent("lg-good", buggy=False, degraded=False, token=token, n=3)
        from agentfabric.studio import gate
        import io, json
        def call(method, path, body=None):
            r = self.client.request(method, path, json=body, headers=self.hdr(idem=method == "POST"))
            return r.status_code, r.json()
        report_path = os.path.join(self.data_dir, "r.json")
        bad = gate.run(["check", "--suite", "lg-release", "--agent", "lg-refund", "--candidate", "lg-bad", "--report", report_path], transport=call, out=io.StringIO())
        self.assertEqual(bad, 1)
        with open(report_path) as handle:
            self.assertEqual(json.load(handle)["contracts"][0]["candidate"]["failing_assertions"], {"provider-has-refund": 3})
        good = gate.run(["check", "--suite", "lg-release", "--agent", "lg-refund", "--candidate", "lg-good", "--report", report_path], transport=call, out=io.StringIO())
        self.assertEqual(good, 0)


if __name__ == "__main__":
    unittest.main()
