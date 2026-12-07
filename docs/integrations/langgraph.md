# LangGraph integration

The adapter is a LangChain callback handler. LangGraph runs on LangChain's callback system, so the handler is a
public, supported extension point: it does not patch LangGraph, wrap your graph, or read private state.

## Install

```bash
pip install langgraph                    # provides langchain-core
# this repository: uv pip install -r requirements-langgraph-test.lock   (pinned set the tests run against)
```

Tested against `langgraph 1.2.24` / `langchain-core 1.8.5` (see `requirements-langgraph-test.lock`). The adapter
imports `langchain_core` lazily and raises an `ImportError` that names what to install.

## Use

```python
from agentfabric.sdk import StudioClient
from agentfabric.integrations.langgraph import AgentFabricCallbackHandler

client = StudioClient("https://studio.example", INGEST_TOKEN, buffered=True)
handler = AgentFabricCallbackHandler(client, agent="support-bot", revision=GIT_SHA)

graph.invoke(state, config={"callbacks": [handler]})
client.flush()
```

Create the ingest token in Studio under Connections (a Python SDK connection). Rotate or revoke it there; see
"Credentials" below. Set `revision` to the value you register as an agent version, because release checks only count
evidence that reports exactly that revision.

## What is recorded

| Recorded (observed from framework callbacks) | Not recorded |
|---|---|
| one execution per graph invocation (subgraphs join their parent) | reasoning inside a node that makes no tool call |
| tool name, arguments, result, error | whether the tool's claim is true |
| final graph output (bounded; disable with `capture_output=False`) | model prompts and completions (not collected) |
| approvals, if you call `handler.execution_for_run(run_id).approval(tool, True, "by")` | anything the agent did not report |

Approvals are **agent-reported**. A release check treats them as observed, not as proof that a human approved.

## Guarantees

* Observation never breaks the agent. Errors inside the handler are swallowed and counted in `handler.dropped`.
* Values are truncated (8,000 characters per string, 50 items per collection); the SDK redacts secrets before send.
* Delivery is buffered with bounded loss reporting (`client.stats()`); see the SDK docs.

## Verifying what the agent claims

Telemetry only says what the agent *reported*. To catch a false claim ("refund succeeded"), register a verification
contract that reads the provider (`receipt`, `provider_state`, `no_duplicate_effects`) and gate releases on it. The
repository's `examples/langgraph_refund_agent.py` is an independently written agent with its own payments service;
`studio_tests/test_langgraph.py` runs it through ingest, contracts and the release gate: the revision that ignores a
failed refund is blocked, the corrected one passes.

## Credentials

* **Rotate**: `POST /v1/connections/{id}/rotate-key {"grace_seconds": 600}` issues a new key. The previous key keeps
  working for the grace window (maximum 24 h) so a running agent can be redeployed without dropping events; with
  `0` it stops immediately. The new token is shown once.
* **Revoke**: `DELETE /v1/connections/{id}/ingest-key` kills every key of the connection at once, including one in a
  grace window. Rotating afterwards issues a working key again.
* Studio shows the key state (active, revoked, grace-window end), never the secret.

## Status of other connectors

| Connector | Status |
|---|---|
| Python SDK / OpenTelemetry (OTLP/HTTP) | implemented, tested |
| LangGraph (this adapter) | implemented, tested against the pinned versions above |
| Native scenario runtime | implemented, tested |
| All other entries in the Studio connector catalog | **planned**, shown disabled; no adapter exists |
