"""Single-owner deterministic execution and explicit external-effect recovery."""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
import os
import threading
from typing import Any, Callable

from .capabilities import LocalCapabilities
from .codec import clone, identifier
from .errors import InvalidTransition, RuntimeBusy, ToolUnavailable, ValidationError
from .state import effect_key, reduce_event
from .storage import Store


TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


@dataclass(frozen=True, slots=True)
class ToolContext:
    namespace: str
    run_id: str
    step_id: str
    inputs: Any
    args: Any
    outputs: dict[str, Any]
    effect_key: str | None
    attempt: int


@dataclass(frozen=True, slots=True)
class _Tool:
    kind: str
    handler: Callable[[ToolContext], Any]


class ToolRegistry:
    """Trusted explicit bindings. Versions are an adapter-author contract.

    No modules are dynamically imported from a workflow. 'pure' is a declaration
    that retry is safe; it does not sandbox the supplied Python function.
    """

    def __init__(self):
        self._tools = {}

    def register(self, name, version, kind, handler):
        identifier(name, "tool name")
        identifier(version, "tool version")
        if kind not in ("pure", "effect") or not callable(handler):
            raise ValidationError("A tool requires a supported kind and callable handler")
        key = (name, version)
        if key in self._tools:
            raise ValidationError("Tool name and version are already bound")
        self._tools[key] = _Tool(kind, handler)

    def _resolve(self, step):
        tool = self._tools.get((step["tool"], step["version"]))
        if tool is None or tool.kind != step["kind"]:
            raise ToolUnavailable("Committed tool name, version and kind must match a registered adapter")
        return tool


class Runtime:
    """A synchronous local runner. Use a context manager to release ownership."""

    def __init__(self, path, registry=None, *, existing_only=False, capabilities=None):
        self._setup(registry, capabilities)
        self._store = Store(path, existing_only=existing_only)

    @classmethod
    def from_store(cls, store, registry=None, *, capabilities=None):
        """Take ownership of an explicitly opened journal, using the same execution loop."""
        runtime = cls.__new__(cls)
        runtime._setup(registry, capabilities)
        store._check()
        runtime._store = store
        return runtime

    def _setup(self, registry, capabilities=None):
        if registry is not None and not isinstance(registry, ToolRegistry):
            raise ValidationError("registry must be a ToolRegistry")
        if capabilities is not None and not isinstance(capabilities, LocalCapabilities):
            raise ValidationError("capabilities must be LocalCapabilities")
        self.capabilities = capabilities
        self.registry = registry if registry is not None else ToolRegistry()
        self._busy = threading.Lock()
        self._pid = os.getpid()

    @contextmanager
    def _command(self):
        self._store._check()
        if not self._busy.acquire(blocking=False):
            raise RuntimeBusy("Runtime is executing another command")
        try:
            yield
        finally:
            self._busy.release()

    def close(self):
        if self._store._closed:
            return
        if os.getpid() != self._pid:
            self._store.close()  # Detach child FD without unlocking parent's flock.
            return
        with self._command():
            self._store.close()

    def __enter__(self):
        self._store._check()
        return self

    def __exit__(self, *_):
        self.close()

    def submit(self, namespace, run_id, definition, inputs):
        with self._command():
            return self._store.admit(namespace, run_id, definition, inputs)

    def replay(self, namespace, run_id, *, use_checkpoint=True):
        """Read and validate history; never execute adapters or recover by writing."""
        with self._command():
            return self._store.replay(namespace, run_id, use_checkpoint=use_checkpoint)

    def events(self, namespace, run_id):
        with self._command():
            return self._store.events(namespace, run_id)

    def checkpoint(self, namespace, run_id, *, at_seq=None):
        with self._command():
            return self._store.checkpoint(namespace, run_id, at_seq=at_seq)

    def _append(self, state, kind, payload):
        return self._store.append(state["namespace"], state["run_id"], state["seq"], kind, payload)

    @staticmethod
    def _recovery_event(state):
        for step in state["definition"]["steps"]:
            if state["steps"][step["id"]]["status"] == "running":
                if step["kind"] == "pure":
                    return "PureRecovered", {"step_id": step["id"]}
                return "EffectUncertain", {"step_id": step["id"], "error": {"type": "InterruptedEffect"}}
        return None

    def _recover(self, state):
        if state["status"] in TERMINAL or state["status"] == "uncertain":
            return state
        event = self._recovery_event(state)
        return self._append(state, *event) if event else state

    @staticmethod
    def _error(exc):
        try:
            name = identifier(type(exc).__name__, "error type")
        except ValidationError:
            name = "ToolExecutionError"
        return {"type": name}

    def run(self, namespace, run_id, *, max_steps=None):
        """Resume committed work; ambiguous external intents suspend dispatch.

        A missing binding is a configuration error and leaves the step pending.
        A pure handler error is a terminal failure. An effect handler error is an
        uncertain outcome, because the handler may already have changed a system.
        """
        if max_steps is not None and (type(max_steps) is not int or max_steps < 1):
            raise ValidationError("max_steps must be a positive integer")
        with self._command():
            state = self._recover(self._store.replay(namespace, run_id))
            completed = 0
            while state["status"] not in TERMINAL and state["status"] != "uncertain":
                step = next(item for item in state["definition"]["steps"]
                            if state["steps"][item["id"]]["status"] == "pending")
                governed = state["definition"]["schema_version"] == 2
                if governed:
                    dispatch = self.capabilities._prepare(namespace, step) if self.capabilities else None
                    if dispatch is None:
                        return self._append(state, "CapabilityRejected", {"step_id": step["id"]})
                else:
                    tool = self.registry._resolve(step)
                key = effect_key(state, step["id"]) if step["kind"] == "effect" else None
                event = "EffectIntent" if key is not None else "PureStarted"
                payload = {"step_id": step["id"]}
                if key is not None:
                    payload["effect_key"] = key
                state = self._append(state, event, payload)
                if not governed:
                    context = ToolContext(
                        namespace=namespace, run_id=run_id, step_id=step["id"],
                        inputs=deepcopy(state["inputs"]), args=deepcopy(step["args"]),
                        outputs={name: deepcopy(value["result"]) for name, value in state["steps"].items()
                                 if value["status"] == "succeeded"}, effect_key=key,
                        attempt=state["steps"][step["id"]]["attempt"],
                    )
                # Never catch persistence failures as if they were provider errors.
                # A crash/commit failure after this call leaves its intent recoverable.
                try:
                    if not governed:
                        result = tool.handler(context)
                    elif key is None:
                        result = dispatch()
                    else:
                        result = dispatch(effect_key=state["steps"][step["id"]]["effect_key"])
                    result = clone(result)
                except Exception as exc:
                    event = "EffectUncertain" if key is not None else "StepFailed"
                    state = self._append(state, event, {"step_id": step["id"], "error": {"type": "AdapterError"} if governed else self._error(exc)})
                    break
                state = self._append(state, "StepSucceeded", {"step_id": step["id"], "result": result})
                completed += 1
                if max_steps is not None and completed >= max_steps:
                    break
            return state

    def cancel(self, namespace, run_id):
        """Cancel between dispatches; unresolved effects remain visible as uncertain."""
        with self._command():
            state = self._recover(self._store.replay(namespace, run_id))
            if state["status"] in TERMINAL or state["cancel_requested"]:
                return state
            return self._append(state, "CancelRequested", {})

    def resolve_effect(self, namespace, run_id, step_id, effect_key, *, attempt, outcome,
                       result=None, evidence):
        """Record trusted external evidence, never infer remote absence from timeout.

        ``attempt`` must be the pending attempt number the evidence describes.
        Outcome is succeeded, failed, or not_applied. Failed/not_applied require
        a null result. This is a local operator boundary, not an authenticated API.
        """
        with self._command():
            if not getattr(self._store, "supports_effect_resolution", True):
                raise InvalidTransition("This store does not support effect resolution")
            result, evidence = clone(result), clone(evidence)
            state = self._store.replay(namespace, run_id)
            payload = {"step_id": step_id, "effect_key": effect_key, "attempt": attempt, "outcome": outcome,
                       "result": result, "evidence": evidence}
            recovery = self._recovery_event(state) if state["status"] not in TERMINAL else None
            candidate = reduce_event(state, *recovery, state["seq"] + 1) if recovery else state
            # Validate the complete requested resolution before committing even a
            # recovery event. Invalid evidence/key cannot mutate history.
            reduce_event(candidate, "EffectResolved", payload, candidate["seq"] + 1)
            if recovery:
                state = self._append(state, *recovery)
            return self._append(state, "EffectResolved", payload)
