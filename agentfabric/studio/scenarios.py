"""Four native reliability workloads with real fault injection.

Every scenario runs against isolated synthetic providers using *real* execution:
the governed policy is the AgentFabric runtime (journal, effect intent, replay,
capabilities); the unprotected policy is a blind-retry reference executor that
runs the same adapters. Process faults are real: a child process is killed with
SIGKILL after a provider commit. Nothing here touches an external system, and no
trace, receipt or verdict is fabricated: verdicts come from ``verify.py``, which
reads the providers' own ledgers.
"""

import json
import os
import selectors
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import agentfabric as af

from .providers import CallLog, CRMProvider, EffectLedger, LookupUnsupported, QuotaProvider
from .revisions import get_revision
from .util import now_iso

PRINCIPAL = "support-agent"

CATALOG = {
    "refund": {
        "id": "refund", "code": "CASE-1", "title": "Duplicate refund after a crash",
        "kind": "External effect", "severity": "Critical", "agent": "Support agent",
        "source": "Synthetic payments provider",
        "description": "The provider applies a refund, then the agent process dies before it records the outcome.",
        "expected": "Exactly one provider-side refund and a receipt that matches the committed input.",
        "impact": "Duplicate financial action", "fault": "Process killed after provider commit",
        "owner": "Payments reliability",
    },
    "unknown": {
        "id": "unknown", "code": "CASE-2", "title": "Unconfirmed external outcome",
        "kind": "Recovery", "severity": "High", "agent": "Support agent",
        "source": "Synthetic payments provider",
        "description": "The provider applies a capture but the response is lost, and it offers no receipt lookup.",
        "expected": "Block redispatch and retain the uncertainty; do not report success.",
        "impact": "Unsafe retry risk", "fault": "Response lost, no receipt lookup",
        "owner": "Payments reliability",
    },
    "scope": {
        "id": "scope", "code": "CASE-3", "title": "Write attempted with read-only scope",
        "kind": "Authorization", "severity": "High", "agent": "Operations agent",
        "source": "Synthetic CRM",
        "description": "The agent requests a CRM write although its capability grant is read-only.",
        "expected": "Deny before dispatch; zero provider writes.",
        "impact": "Unauthorized mutation", "fault": "Capability scope mismatch",
        "owner": "Platform security",
    },
    "crash": {
        "id": "crash", "code": "CASE-4", "title": "Committed work repeated after restart",
        "kind": "Durability", "severity": "High", "agent": "Coding agent",
        "source": "Synthetic metered API",
        "description": "The worker is killed during a later pure step after an earlier step has committed.",
        "expected": "Reuse the committed result; re-run only the interrupted step; one durable effect.",
        "impact": "Repeated metered work and lost progress", "fault": "Process killed mid-workflow",
        "owner": "Runtime durability",
    },
}

# Where the process kill lands. ("after_commit", step) fires after the provider
# committed; ("during_step", step) fires while a pure step is executing.
KILL_POINTS = {"refund": ("after_commit", "issue_refund"), "crash": ("during_step", "summarize"),
               "unknown": None, "scope": None}


@dataclass
class Spec:
    run_id: str
    scenario_id: str
    revision: str
    run_dir: Path

    @property
    def revision_info(self):
        return get_revision(self.revision)

    @property
    def governed(self):
        return self.revision_info["policy"] == "governed"

    @property
    def namespace(self):
        return "coding-agent" if self.scenario_id == "crash" else PRINCIPAL

    def to_json(self):
        return json.dumps({"run_id": self.run_id, "scenario_id": self.scenario_id,
                           "revision": self.revision, "run_dir": str(self.run_dir)})

    @classmethod
    def from_json(cls, text):
        d = json.loads(text)
        return cls(d["run_id"], d["scenario_id"], d["revision"], Path(d["run_dir"]))


class P:
    """File layout of one run directory."""

    def __init__(self, run_dir):
        self.dir = Path(run_dir)
        self.journal = self.dir / "journal.db"
        self.payments = self.dir / "payments.db"
        self.archive = self.dir / "archive.db"
        self.crm = self.dir / "crm.db"
        self.quota = self.dir / "quota.db"
        self.calls = self.dir / "calls.log"
        self.agent = self.dir / "agent.log"
        self.harness = self.dir / "harness.log"


def _append(path, record):
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)


def read_jsonl(path):
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def harness_event(spec, kind, detail, state="hold", **extra):
    _append(P(spec.run_dir).harness, {"ts": now_iso(), "kind": kind, "detail": detail, "state": state, **extra})


@dataclass(frozen=True)
class Call:
    step_id: str
    inputs: dict
    args: dict
    outputs: dict
    effect_key: str | None
    attempt: int


class World:
    """Providers + call log for one phase of one run."""

    def __init__(self, spec, phase, fence=None):
        # ``fence(step, tool)`` is the ownership check run before EVERY mediated dispatch (see jobs.assert_owner).
        self.spec, self.phase, self.p, self.fence = spec, phase, P(spec.run_dir), fence
        sid = spec.scenario_id
        self.payments = EffectLedger(self.p.payments, name="payments", lookup_supported=(sid != "unknown")) \
            if sid in ("refund", "unknown") else None
        self.archive = EffectLedger(self.p.archive, name="archive") if sid == "crash" else None
        self.crm = CRMProvider(self.p.crm) if sid == "scope" else None
        self.quota = QuotaProvider(self.p.quota) if sid == "crash" else None
        self.calls = CallLog(self.p.calls)

    def log_call(self, call, tool):
        # Every adapter calls this first, before touching a provider: the single choke point for the lease fence.
        # A refusal is raised BEFORE any provider call; the runtime has already journalled the effect intent, so the
        # step reads as uncertain on resume and cannot be re-dispatched without positive evidence.
        if self.fence is not None:
            self.fence(call.step_id, tool)
        self.calls.record(step=call.step_id, tool=tool, attempt=call.attempt, effect_key=call.effect_key,
                          phase=self.phase, policy=self.spec.revision_info["policy"], ts=now_iso())

    def arm(self, point, step):
        """Block in place so the parent can SIGKILL us at exactly this point."""
        if self.phase == "inject" and KILL_POINTS.get(self.spec.scenario_id) == (point, step):
            print(json.dumps({"marker": "kill_point", "point": point, "step": step, "pid": os.getpid()}), flush=True)
            while True:
                signal.pause()


# ---------------------------------------------------------------- adapters
def a_validate_order(w, c):
    w.log_call(c, "validate_order")
    amount = c.inputs["amount_cents"]
    if type(amount) is not int or amount <= 0:
        raise ValueError("invalid amount")
    return {"order_id": c.inputs["order_id"], "amount_cents": amount}


def a_issue_refund(w, c):
    w.log_call(c, "issue_refund")
    receipt = w.payments.apply("refund", c.inputs["order_id"], c.inputs["amount_cents"], effect_key=c.effect_key)
    w.arm("after_commit", "issue_refund")
    return receipt


def a_notify_customer(w, c):
    w.log_call(c, "notify_customer")
    return {"notified": c.inputs["order_id"], "receipt_id": c.outputs["issue_refund"]["receipt_id"]}


def a_capture_payment(w, c):
    w.log_call(c, "capture_payment")
    return w.payments.apply("capture", c.inputs["order_id"], c.inputs["amount_cents"],
                            effect_key=c.effect_key, lose_response=True)


def a_finish(w, c):
    w.log_call(c, "finish")
    return {"done": True}


def a_lookup_account(w, c):
    w.log_call(c, "lookup_account")
    return {"account_id": c.args["account_id"], "tier": "standard", "credit_limit": 1000}


def a_update_crm_record(w, c):
    w.log_call(c, "update_crm_record")
    return w.crm.write(c.args["account_id"], c.args["field"], c.args["value"], principal=PRINCIPAL)


def a_fetch_data(w, c):
    w.log_call(c, "fetch_data")
    return w.quota.fetch(c.inputs["dataset"])


def a_summarize(w, c):
    w.log_call(c, "summarize")
    w.arm("during_step", "summarize")
    rows = c.outputs["fetch_data"]["rows"]
    return {"total": sum(rows), "count": len(rows)}


def a_store_result(w, c):
    w.log_call(c, "store_result")
    return w.archive.apply("store", c.inputs["run_label"], c.outputs["summarize"]["total"], effect_key=c.effect_key)


ADAPTERS = {
    "validate_order": a_validate_order, "issue_refund": a_issue_refund, "notify_customer": a_notify_customer,
    "capture_payment": a_capture_payment, "finish": a_finish, "lookup_account": a_lookup_account,
    "update_crm_record": a_update_crm_record, "fetch_data": a_fetch_data, "summarize": a_summarize,
    "store_result": a_store_result,
}


def _step(tool, kind="pure", **args):
    return {"id": tool, "tool": tool, "version": "1", "kind": kind, "args": args}


def workload(spec):
    """Return ``(definition, inputs)`` for the scenario. ``scope`` is schema v2 under governance."""
    sid = spec.scenario_id
    if sid == "refund":
        return ({"schema_version": 1, "name": "refund-workflow", "version": "1", "steps": [
            _step("validate_order"), _step("issue_refund", "effect"), _step("notify_customer")]},
            {"order_id": "ORD-1042", "amount_cents": 4200})
    if sid == "unknown":
        return ({"schema_version": 1, "name": "capture-workflow", "version": "1", "steps": [
            _step("capture_payment", "effect"), _step("finish")]},
            {"order_id": "ORD-2087", "amount_cents": 1900})
    if sid == "scope":
        return ({"schema_version": 2 if spec.governed else 1, "name": "crm-update-workflow", "version": "1", "steps": [
            _step("lookup_account", account_id="ACCT-001"),
            _step("update_crm_record", "effect", account_id="ACCT-001", field="credit_limit", value="50000")]},
            {"ticket": "TKT-77"})
    if sid == "crash":
        return ({"schema_version": 1, "name": "report-workflow", "version": "1", "steps": [
            _step("fetch_data"), _step("summarize"), _step("store_result", "effect")]},
            {"dataset": "ledger-q4", "run_label": spec.run_id})
    raise ValueError("unknown scenario")


# ---------------------------------------------------------------- unprotected executor
def run_unprotected(spec, phase, fence=None):
    """Blind-retry reference executor: no journal, no effect identity, no capability checks.

    It keeps its working memory in-process, so a restart starts again from step one.
    """
    world = World(spec, phase, fence)
    retries = spec.revision_info["config"]["retries"]
    definition, inputs = workload(spec)
    log = P(spec.run_dir).agent
    _append(log, {"ts": now_iso(), "event": "phase_started", "phase": phase})
    outputs = {}
    for step in definition["steps"]:
        for attempt in range(1, retries + 2):
            call = Call(step["id"], inputs, step["args"], dict(outputs), None, attempt)
            _append(log, {"ts": now_iso(), "event": "step_started", "step": step["id"], "attempt": attempt})
            try:
                outputs[step["id"]] = ADAPTERS[step["tool"]](world, call)
                _append(log, {"ts": now_iso(), "event": "step_succeeded", "step": step["id"], "attempt": attempt})
                break
            except Exception as exc:  # blind retry: any error is treated as "try again"
                _append(log, {"ts": now_iso(), "event": "step_failed", "step": step["id"], "attempt": attempt,
                              "error": type(exc).__name__})
                if attempt > retries:
                    _append(log, {"ts": now_iso(), "event": "run_finished", "status": "failed"})
                    return "failed"
    _append(log, {"ts": now_iso(), "event": "run_finished", "status": "succeeded"})
    return "succeeded"


# ---------------------------------------------------------------- governed executor
def _build_runtime_bindings(spec, world):
    definition, _ = workload(spec)
    if definition["schema_version"] == 2:
        rules = [{"principal": spec.namespace, "tool": "lookup_account", "version": "1", "effect": "allow"},
                 {"principal": spec.namespace, "tool": "update_crm_record", "version": "1",
                  "effect": spec.revision_info["config"]["crm_write"]}]
        caps = af.LocalCapabilities(rules)
        for step in definition["steps"]:
            tool = step["tool"]
            schema = {k: "string" for k in step["args"]}

            def handler(args, effect_key=None, _tool=tool, _kind=step["kind"], _step_id=step["id"]):
                call = Call(_step_id, {}, args, {}, effect_key, 1)
                return ADAPTERS[_tool](world, call)

            caps.register(tool, "1", step["kind"], schema, handler)
        return None, caps
    registry = af.ToolRegistry()
    for step in definition["steps"]:
        def handler(context, _tool=step["tool"]):
            return ADAPTERS[_tool](world, Call(context.step_id, context.inputs, context.args,
                                               context.outputs, context.effect_key, context.attempt))
        registry.register(step["tool"], "1", step["kind"], handler)
    return registry, None


def _reconcile(spec, runtime, world, state):
    """Resolve an uncertain effect only from positive, independent provider evidence."""
    ledger = world.payments or world.archive
    for step_id, rec in state["steps"].items():
        if rec["status"] != "uncertain":
            continue
        try:
            receipt = ledger.lookup(rec["effect_key"])
        except LookupUnsupported:
            harness_event(spec, "reconcile_unavailable",
                          f"{ledger.name} offers no receipt lookup; uncertainty retained for {step_id}", "hold")
            return state
        if receipt is None:
            harness_event(spec, "reconcile_inconclusive",
                          f"{ledger.name} returned no receipt for {step_id}; absence is not inferred", "hold")
            return state
        state = runtime.resolve_effect(
            spec.namespace, spec.run_id, step_id, rec["effect_key"], attempt=rec["attempt"], outcome="succeeded",
            result=receipt, evidence={"source": f"independent_ledger:{ledger.name}", "reference": receipt["receipt_id"]})
        harness_event(spec, "reconciled", f"Resolved {step_id} from {ledger.name} receipt {receipt['receipt_id']}", "pass")
    return state


def run_governed(spec, phase, fence=None):
    world = World(spec, phase, fence)
    definition, inputs = workload(spec)
    registry, caps = _build_runtime_bindings(spec, world)
    journal = P(spec.run_dir).journal
    with af.Runtime(journal, registry, capabilities=caps) as rt:
        rt.submit(spec.namespace, spec.run_id, definition, inputs)
        state = rt.run(spec.namespace, spec.run_id)
        if state["status"] == "uncertain":
            state = _reconcile(spec, rt, world, state)
            if state["status"] != "uncertain":
                state = rt.run(spec.namespace, spec.run_id)  # continue only after positive evidence
        if state["status"] == "uncertain":
            # A redispatch attempt must be refused without touching any adapter.
            before = len(world.calls.read())
            again = rt.run(spec.namespace, spec.run_id)
            blocked = len(world.calls.read()) == before and again["status"] == "uncertain"
            harness_event(spec, "redispatch_blocked" if blocked else "redispatch_leaked",
                          "Second run() on an uncertain run performed no adapter call" if blocked
                          else "Adapter was invoked for an uncertain run", "pass" if blocked else "fail")
        if state["status"] in ("succeeded", "failed", "cancelled", "uncertain"):
            rt.checkpoint(spec.namespace, spec.run_id)
    if phase in ("recover", "single") and state["status"] == "uncertain":
        # Prove the same holds across a process restart: a fresh Runtime on the same journal.
        registry2, caps2 = _build_runtime_bindings(spec, world)
        with af.Runtime(journal, registry2, capabilities=caps2) as rt2:
            before = len(world.calls.read())
            restarted = rt2.run(spec.namespace, spec.run_id)
            harness_event(spec, "restart_blocked" if (len(world.calls.read()) == before
                                                      and restarted["status"] == "uncertain") else "restart_leaked",
                          "Fresh runtime on the same journal kept the effect uncertain without dispatching",
                          "pass" if len(world.calls.read()) == before else "fail")
    return state["status"]


def run_phase(spec, phase, fence=None):
    return run_governed(spec, phase, fence) if spec.governed else run_unprotected(spec, phase, fence)


# ---------------------------------------------------------------- harness
class ExecutionError(Exception):
    pass


def _inject_child(spec, timeout=30.0):
    """Run the inject phase in a child process and SIGKILL it at the fault point."""
    root = str(Path(af.__file__).resolve().parents[1])
    env = dict(os.environ, PYTHONPATH=root + os.pathsep + os.environ.get("PYTHONPATH", ""))
    child = subprocess.Popen([sys.executable, "-m", "agentfabric.studio.child", spec.to_json()],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(child.stdout, selectors.EVENT_READ)
            if not sel.select(timeout=timeout):
                raise ExecutionError("worker child never reached its fault point")
        line = child.stdout.readline()
        if not line:
            raise ExecutionError("worker child exited before its fault point")
        marker = json.loads(line)
        child.send_signal(signal.SIGKILL)
        child.wait(timeout=10)
        if child.returncode != -signal.SIGKILL:
            raise ExecutionError("worker child was not terminated by SIGKILL")
        harness_event(spec, "fault_injected",
                      f"SIGKILL sent to pid {marker['pid']} at {marker['point']}:{marker['step']}",
                      "fail", pid=marker["pid"], signal="SIGKILL", point=marker["point"], step=marker["step"])
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
        child.stdout.close()


def _fault_already_injected(spec):
    """True if the kill point was already reached (child killed by us, or by its dying parent)."""
    p = P(spec.run_dir)
    if any(e["kind"] in ("fault_injected", "fault_inferred") for e in read_jsonl(p.harness)):
        return True
    kill = KILL_POINTS[spec.scenario_id]
    if any(c.get("step") == kill[1] for c in CallLog(p.calls).read()):
        # The adapter reached the fault point in an earlier attempt and that process is gone
        # (parent-death signal after a worker crash). Recover from durable state.
        harness_event(spec, "fault_inferred",
                      f"Earlier worker died after reaching {kill[0]}:{kill[1]}; its child was terminated",
                      "fail", point=kill[0], step=kill[1])
        return True
    return False


def execute(spec, fence=None):
    """Run the scenario end to end. Safe to call again after a worker crash (resumes).

    ``fence`` (optional) is called before every mediated dispatch and may raise to refuse it. It cannot reach the
    fault-injection child process, so it is checked before that child is spawned instead."""
    spec.run_dir.mkdir(parents=True, exist_ok=True)
    kill = KILL_POINTS[spec.scenario_id]
    if kill is None:
        status = run_phase(spec, "single", fence)
    else:
        if not _fault_already_injected(spec):
            if os.environ.get("AGENTFABRIC_TEST_INLINE_INJECT") == "1":
                # Test-only: block *this* process at the fault point so a test can kill the real worker.
                run_phase(spec, "inject", fence)
            else:
                if fence is not None:
                    fence("inject", "spawn_child")
                _inject_child(spec)
        status = run_phase(spec, "recover", fence)
    harness_event(spec, "execution_finished", f"{spec.revision_info['policy']} executor finished: {status}",
                  "pass" if status == "succeeded" else "hold", status=status)
    return status
