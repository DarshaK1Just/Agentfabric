"""LangGraph adapter, built only on public APIs.

LangGraph runs on LangChain's callback system. Pass the handler in the run config and every graph invocation is
reported to AgentFabric as one execution, with each tool call, result and error as events:

    from agentfabric.sdk import StudioClient          # or agentfabric.sdk.StudioClient(...)
    from agentfabric.integrations.langgraph import AgentFabricCallbackHandler

    client = StudioClient("http://studio.example", token, buffered=True)
    handler = AgentFabricCallbackHandler(client, agent="support-bot", revision=GIT_SHA)
    graph.invoke(state, config={"callbacks": [handler]})
    client.flush()

What it records (observed, from the framework's own callbacks): graph start and finish, tool name, tool arguments, tool
result or error, the final graph output (bounded). What it does NOT do: it does not see inside a node that makes no
tool call, it does not intercept or alter execution, and it cannot prove a tool's claim is true. Pair it with a
verification contract that checks provider state independently.

Observation never breaks the agent: any failure inside the handler is swallowed and counted in ``handler.dropped``.
Large values are truncated; the SDK redacts secrets before anything leaves the process.
"""
import json
import threading

try:  # pragma: no cover - exercised only when langchain-core is installed
    from langchain_core.callbacks import BaseCallbackHandler
    AVAILABLE = True
except ImportError:  # pragma: no cover
    BaseCallbackHandler = object
    AVAILABLE = False

MAX_VALUE_CHARS = 8000
INSTALL_HINT = "install the LangGraph extras first: pip install langgraph (provides langchain-core)"


def _jsonable(value, depth=0):
    """Reduce framework objects to bounded JSON the SDK can send."""
    if depth > 6:
        return "<truncated: too deep>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= MAX_VALUE_CHARS else value[:MAX_VALUE_CHARS] + "…<truncated>"
    if isinstance(value, dict):
        return {str(k)[:80]: _jsonable(v, depth + 1) for k, v in list(value.items())[:50]}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v, depth + 1) for v in list(value)[:50]]
    content = getattr(value, "content", None)  # ToolMessage and other messages
    if content is not None:
        return _jsonable(content, depth + 1)
    return _jsonable(repr(value), depth + 1)


def _parse(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


class AgentFabricCallbackHandler(BaseCallbackHandler):
    raise_error = False  # LangChain: a handler error must never fail the run

    def __init__(self, client, *, agent, revision=None, capture_output=True):
        if not AVAILABLE:
            raise ImportError(INSTALL_HINT)
        super().__init__()
        self.client, self.agent, self.revision, self.capture_output = client, agent, revision, capture_output
        self.dropped = 0
        self._lock = threading.Lock()
        self._root_of = {}     # run_id -> root run_id
        self._executions = {}  # root run_id -> Execution
        self._tools = {}       # tool run_id -> tool name
        self._failed = set()   # roots that saw an error

    # ------------------------------------------------------------------ helpers
    def _guard(self, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:  # observation must not affect the agent
            self.dropped += 1
            return None

    def _execution_for(self, run_id, parent_run_id):
        with self._lock:
            if parent_run_id is None and run_id not in self._root_of:
                self._root_of[run_id] = run_id
                execution = self.client.execution(str(run_id), agent=self.agent, revision=self.revision)
                self._executions[run_id] = execution
                execution.start()
                return execution
            root = self._root_of.get(parent_run_id)
            if root is not None:
                self._root_of[run_id] = root
                return self._executions.get(root)
            return None

    def execution_for_run(self, run_id):
        """The AgentFabric Execution a LangChain run belongs to (for example to record an approval)."""
        with self._lock:
            return self._executions.get(self._root_of.get(run_id))

    # ------------------------------------------------------------------ graph / chain
    def on_chain_start(self, serialized, inputs, *, run_id, parent_run_id=None, **kwargs):
        self._guard(self._execution_for, run_id, parent_run_id)

    def on_chain_end(self, outputs, *, run_id, parent_run_id=None, **kwargs):
        def finish():
            with self._lock:
                execution = self._executions.pop(run_id, None) if parent_run_id is None else None
                failed = run_id in self._failed
                self._failed.discard(run_id)
            if execution is not None:
                payload = {"output": _jsonable(outputs)} if self.capture_output else {}
                execution.finish("failed" if failed else "succeeded", **payload)
        self._guard(finish)

    def on_chain_error(self, error, *, run_id, parent_run_id=None, **kwargs):
        def fail():
            with self._lock:
                root = self._root_of.get(run_id)
                execution = self._executions.get(root)
                is_root = parent_run_id is None
                if is_root:
                    self._executions.pop(run_id, None)
            if execution is not None and is_root:
                execution.error(type(error).__name__, str(error))
                execution.finish("failed")
        self._guard(fail)

    # ------------------------------------------------------------------ tools
    def on_tool_start(self, serialized, input_str, *, run_id, parent_run_id=None, inputs=None, **kwargs):
        def start():
            execution = self._execution_for(run_id, parent_run_id)
            name = (serialized or {}).get("name") or kwargs.get("name") or "tool"
            self._tools[run_id] = name
            if execution is not None:
                args = _jsonable(inputs) if isinstance(inputs, dict) else {"input": _jsonable(_parse(input_str))}
                execution.tool_call(name, args)
        self._guard(start)

    def on_tool_end(self, output, *, run_id, parent_run_id=None, **kwargs):
        def end():
            name = self._tools.pop(run_id, "tool")
            execution = self.execution_for_run(run_id)
            if execution is not None:
                execution.tool_result(name, _jsonable(output))
        self._guard(end)

    def on_tool_error(self, error, *, run_id, parent_run_id=None, **kwargs):
        def fail():
            name = self._tools.pop(run_id, "tool")
            with self._lock:
                root = self._root_of.get(run_id)
                self._failed.add(root)
            execution = self.execution_for_run(run_id)
            if execution is not None:
                execution.tool_result(name, {"error": type(error).__name__})
                execution.error(type(error).__name__, str(error))
        self._guard(fail)
