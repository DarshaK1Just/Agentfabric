"""One end-to-end demonstration: connect -> observe -> diagnose -> find missing evidence -> approve verification -> establish outcome -> assess change impact.

Everything is real and local: a Studio API served by uvicorn on a free port, a separate stateful "orders" business service over HTTP (bearer
auth, account identity, object read-back), and a multi-service checkout application instrumented with the genuine OpenTelemetry SDK exporting
OTLP/HTTP to Studio. The orders service is a local test double of a business system (labelled as such); nothing here touches a real provider.

    python examples/unified_reliability_demo.py [--out DIR]

Requires the studio lock plus requirements-otel-test.lock. The script asserts every claim it prints and exits non-zero if one fails, and it
writes its transcript to a new uniquely named file (never overwriting). NOT YET EXECUTED: written during the benchmark window.
"""
import argparse
import json
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import uvicorn  # noqa: E402
from opentelemetry import trace  # noqa: E402
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter  # noqa: E402
from opentelemetry.sdk.resources import Resource  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.trace import Status, StatusCode  # noqa: E402

from agentfabric.studio.api import create_app  # noqa: E402
from agentfabric.studio.auth import create_key, create_workspace  # noqa: E402
from agentfabric.studio.config import Settings  # noqa: E402
from agentfabric.studio.db import open_db  # noqa: E402
from agentfabric.studio.vault import generate_key  # noqa: E402

SERVICE_TOKEN = "orders-service-token-0123456789"
TRANSCRIPT = []


def say(stage, message, **facts):
    TRANSCRIPT.append({"stage": stage, "message": message, **facts})
    print(f"[{stage}] {message}" + (f"  {json.dumps(facts, default=str)}" if facts else ""))


def require(condition, message):
    if not condition:
        say("FAILED", message)
        raise SystemExit(f"demo assertion failed: {message}")


class OrdersService:
    """A separate business system the product can only read over HTTP: its own state, bearer auth, account identity."""

    def __init__(self):
        self.state = {f"ord_{i:03d}": "paid" for i in range(1, 41)}
        self.state["ord_fs"] = "pending_review"  # the application will claim success for this one
        self.state["ord_fp"] = "paid"            # the application will report failure although the charge went through
        self.writes = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.headers.get("Authorization") != f"Bearer {SERVICE_TOKEN}":
                    return self._send(401, {})
                if self.path == "/health":
                    return self._send(200, {"ok": True})
                if self.path == "/v1/account":
                    return self._send(200, {"account": {"id": "acct_demo"}, "mode": "test"})
                if self.path.startswith("/v1/orders?") or self.path == "/v1/orders":
                    return self._send(200, {"items": [{"id": k, "status": v} for k, v in sorted(outer.state.items())], "next_cursor": None})
                if self.path.startswith("/v1/orders/"):
                    ident = self.path.rsplit("/", 1)[1]
                    return self._send(200, {"id": ident, "status": outer.state[ident]}) if ident in outer.state else self._send(404, {})
                self._send(404, {})

            def do_POST(self):  # the product must never send one; recorded to prove it
                outer.writes.append(self.path)
                self._send(405, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


class Studio:
    def __init__(self, workdir):
        settings = Settings(data_dir=Path(workdir), artifact_store=f"file://{workdir}/store", secret_keys="k1:" + generate_key(), connector_allow_private=True,
                            rate_limits="read=6000000,write=6000000,ingest=6000000,workspace=60000000")
        conn = open_db(settings)
        workspace = create_workspace(conn, "demo")
        _, self.key = create_key(conn, workspace, "operator", "demo-operator", permissions=["secrets"])
        conn.close()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.server = uvicorn.Server(uvicorn.Config(create_app(settings), host="127.0.0.1", port=port, log_level="warning"))
        threading.Thread(target=self.server.run, daemon=True).start()
        for _ in range(100):
            try:
                urllib.request.urlopen(self.url + "/v1/health", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        else:
            raise SystemExit("Studio did not start")

    def call(self, method, path, body=None, key=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method,
                                         headers={"Authorization": f"Bearer {key or self.key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                text = response.read().decode()
                return response.status, (json.loads(text) if text else None)
        except urllib.error.HTTPError as exc:
            text = exc.read().decode()
            return exc.code, (json.loads(text) if text else None)


class CheckoutApp:
    """frontend -> orders -> payments, each service its own tracer provider with its own resource, exporting through the real OTLP exporter."""

    def __init__(self, studio_url, ingest_token):
        self.endpoint, self.headers, self.providers = studio_url + "/v1/otlp/v1/traces", {"Authorization": f"Bearer {ingest_token}"}, {}

    def tracer(self, service, version):
        key = (service, version)
        if key not in self.providers:
            provider = TracerProvider(resource=Resource.create({"service.name": service, "service.version": version}))
            provider.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter(endpoint=self.endpoint, headers=self.headers)))
            self.providers[key] = provider
        return self.providers[key].get_tracer("demo.checkout")

    def checkout(self, order_id, payments_version, *, payment_fails=False, claim_success_anyway=False, drop_root=False):
        """Returns the trace id. ``payment_fails`` makes payments error; ``claim_success_anyway`` makes the frontend report 200 even so (a masked failure)."""
        frontend, orders, payments = self.tracer("frontend", "v7"), self.tracer("orders", "v3"), self.tracer("payments", payments_version)
        root = frontend.start_span("POST /checkout")
        ctx = trace.set_span_in_context(root)
        root.set_attribute("order.id", order_id)
        order = orders.start_span("create order", context=ctx)
        pay = payments.start_span("charge card", context=trace.set_span_in_context(order))
        if payment_fails:
            pay.record_exception(RuntimeError("upstream timed out"))
            pay.set_attribute("http.response.status_code", 504)
            pay.set_status(Status(StatusCode.ERROR, "upstream timed out"))
        else:
            pay.set_attribute("http.response.status_code", 200)
        pay.end()
        if payment_fails:
            order.set_attribute("http.response.status_code", 500)
            order.set_status(Status(StatusCode.ERROR, "payment failed"))
        order.end()
        reported_ok = claim_success_anyway or not payment_fails
        root.set_attribute("http.response.status_code", 200 if reported_ok else 504)
        if not reported_ok:
            root.set_status(Status(StatusCode.ERROR, "checkout failed"))
        trace_id = format(root.get_span_context().trace_id, "032x")
        if not drop_root:
            root.end()
        return trace_id


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "benchmarks" / "results"))
    args = parser.parse_args()
    started = time.time()
    with tempfile.TemporaryDirectory() as workdir:
        orders = OrdersService()
        studio = Studio(workdir)
        call = studio.call

        # ---- 1. CONNECT: an authenticated business system becomes a verified, read-only source (L3) through explicit evidence
        manifest = {"schema": "agentfabric.connector/v1", "id": "demo.orders", "name": "Demo orders service", "version": "1.0.0", "category": "business_application",
                    "mechanism": "http", "source": {"origin": "custom", "license": "proprietary"}, "auth": {"scheme": "bearer"},
                    "health": {"method": "GET", "path": "/health", "expect_status": [200]},
                    "observe": {"path": "/v1/orders", "method": "GET", "record": {"key": "$.id"}},
                    "capabilities": {"L1": {"supported": True}, "L2": {"supported": True}, "L3": {"supported": True}},
                    "verification": {"read_only": True, "objects": {"order": {"method": "GET", "path": "/v1/orders/{id}"}},
                                     "authority": {"account_path": "/v1/account", "account_field": "account.id", "environment_field": "mode"}}}
        status, body = call("POST", "/v1/connectors/catalog/import", {"entries": [manifest]})
        require(status == 200 and body["counts"]["schema_valid"] == 1, "manifest imported")
        status, cx = call("POST", "/v1/connectors", {"entry_id": "demo.orders", "name": "orders", "base_url": orders.url, "credential": SERVICE_TOKEN,
                                                    "expected_account": "acct_demo", "expected_environment": "test"})
        require(status == 201, f"connector created: {cx}")
        cid = cx["id"]
        status, cx = call("POST", f"/v1/connectors/{cid}/check")
        require(cx["status"] == "connected" and not cx["executed"], "health check proves reachability only")
        say("1 connect", "health check passed; this is reachability, not integration", connected=cx["status"], executed=cx["executed"])

        # ---- 2. OBSERVE: durable, deduplicated observations of the business system; authority still L1
        status, cx = call("POST", f"/v1/connectors/{cid}/pull")
        require(status == 200 and cx["pull"]["new_records"] == 42, f"pull stored the orders: {cx.get('pull')}")
        require(cx["granted_levels"] == ["L1"], "observation confers no authority")
        status, again = call("POST", f"/v1/connectors/{cid}/pull")
        require(again["pull"]["duplicate_records"] == 42 and again["pull"]["new_records"] == 0, "a second pull stores nothing twice")
        say("2 observe", "orders read and stored as connector observations with provenance", new=cx["pull"]["new_records"], repeat_duplicates=again["pull"]["duplicate_records"])
        for level in ("L2",):
            require(call("POST", f"/v1/connectors/{cid}/grant", {"level": level})[0] == 200, "L2 granted after a real data exchange")
        status, cx = call("POST", f"/v1/connectors/{cid}/verify")
        require(cx["verified_level"] == "L3" and cx["bound_account"] == "acct_demo", "provider reported the account it belongs to")
        require(call("POST", f"/v1/connectors/{cid}/grant", {"level": "L3"})[0] == 200, "L3 granted on current authority")
        status, binding = call("POST", "/v1/intelligence/bindings", {"name": "order-paid", "connector_id": cid, "object": "order", "id_attribute": "order.id",
                                                                      "field": "status", "expected": "paid"})
        require(status == 201 and binding["valid"], "an operator authorized the order object as the independent source")
        say("2 observe", "verification authority established and explicitly bound", account=cx["bound_account"], binding=binding["id"])

        # ---- the application emits real OpenTelemetry spans
        status, conn_body = call("POST", "/v1/connections", {"kind": "python_sdk", "name": "checkout"})
        app = CheckoutApp(studio.url, conn_body["ingest_token"])
        for i in range(1, 36):
            app.checkout(f"ord_{i:03d}", "payments-1.4")
        say("2 observe", "35 healthy checkouts exported with the genuine OpenTelemetry SDK (payments 1.4)")

        # ---- the new payments release ships; half the traffic fails; one request is a telemetry-invisible false success; one reported failure hides a charge
        failing_ids = []
        for i in range(1, 36):
            fail = i % 2 == 0
            tid = app.checkout(f"ord_{i:03d}", "payments-1.5", payment_fails=fail)
            if fail:
                failing_ids.append(tid)
        false_success = app.checkout("ord_fs", "payments-1.5")  # every span is healthy and the app reports 200, yet the business system disagrees
        failure_with_effect = app.checkout("ord_fp", "payments-1.5", payment_fails=True)
        incomplete = app.checkout("ord_005", "payments-1.5", drop_root=True)

        # ---- 3. DIAGNOSE
        require(call("POST", "/v1/intelligence/project")[1]["complete"], "projection complete")
        status, inv = call("GET", f"/v1/intelligence/traces/{failing_ids[0]}/investigation")
        best = inv["hypotheses"][0]
        require(inv["verdict"] == "failure_observed" and inv["cause"] == "not_established", "failure observed, no cause asserted")
        require(best["origin_service"] == "payments" and best["category"] == "tool_or_provider_failure", f"diagnosis names the failing service and class: {best['category']}")
        say("3 diagnose", "evidence-backed hypothesis, cause not asserted", origin=best["origin_service"], category=best["category"], confidence=best["confidence"],
            basis=best["basis"], alternatives=best["alternatives"], uncertainty=inv["uncertainty"][:1])

        # ---- 4. IDENTIFY MISSING EVIDENCE: the application claims success for ord_fs; telemetry alone cannot establish the business outcome
        status, report = call("GET", f"/v1/intelligence/traces/{false_success}/evidence-gaps")
        require([g["kind"] for g in report["gaps"]] == ["no_independent_outcome"] and report["observed_application_outcome"] == "success_claimed", f"gap report: {report['gaps']}")
        step = report["plan"]["steps"][0]
        require(step["action"] == "readonly_provider_read" and step["can_run"] and step["side_effects"] == "none", "a read-only step is proposed")
        say("4 missing evidence", "success claimed, business outcome unestablished; read-only verification proposed",
            blocks=report["gaps"][0]["blocks"], step=step["action"], authorization=step["authorization"]["state"])
        status, assurance = call("GET", f"/v1/intelligence/traces/{false_success}/assurance?binding={binding['id']}")
        require(assurance["independent_outcome"] == "unverified" and assurance["reason"] == "no_verification_performed", "nothing is verified before approval")

        # ---- 5. APPROVE VERIFICATION and 6. ESTABLISH THE OUTCOME
        status, plan = call("POST", f"/v1/intelligence/traces/{false_success}/verification-plans")
        plan_id, step_id = plan["plan"]["plan_id"], plan["plan"]["steps"][0]["step_id"]
        require(call("POST", f"/v1/intelligence/verification-plans/{plan_id}/steps/{step_id}/execute")[0] == 409, "execution without approval is refused")
        require(call("POST", f"/v1/intelligence/verification-plans/{plan_id}/steps/{step_id}/approve")[0] == 200, "operator approved exactly this step")
        status, done = call("POST", f"/v1/intelligence/verification-plans/{plan_id}/steps/{step_id}/execute")
        require(status == 200 and done["plan"]["steps"][0]["status"] == "done", f"step executed: {done}")
        status, assurance = call("GET", f"/v1/intelligence/traces/{false_success}/assurance?binding={binding['id']}")
        require(assurance["observed_application_outcome"] == "success_claimed" and assurance["independent_outcome"] == "verified_other_state"
                and assurance["discrepancy"] == "claimed_success_differs_from_provider_state", f"outcome established: {assurance}")
        say("6 establish outcome", "the application claimed success; the independent read found another state", observed=assurance["observed_application_outcome"],
            independent=assurance["independent_outcome"], provider_value=assurance["provider_value"], discrepancy=assurance["discrepancy"],
            integrity=assurance["evidence_integrity"]["verified"], completeness=assurance["evidence_completeness"]["state"])
        # the second case: a reported failure whose charge actually went through: a retry would duplicate it
        status, report = call("GET", f"/v1/intelligence/traces/{failure_with_effect}/evidence-gaps")
        plan = call("POST", f"/v1/intelligence/traces/{failure_with_effect}/verification-plans")[1]
        pid, sid = plan["plan"]["plan_id"], plan["plan"]["steps"][0]["step_id"]
        call("POST", f"/v1/intelligence/verification-plans/{pid}/steps/{sid}/approve")
        call("POST", f"/v1/intelligence/verification-plans/{pid}/steps/{sid}/execute")
        status, second = call("GET", f"/v1/intelligence/traces/{failure_with_effect}/assurance?binding={binding['id']}")
        require(second["discrepancy"] == "failure_reported_but_effect_present" and second["repeat_guidance"] == "do_not_repeat_until_resolved", f"{second}")
        say("6 establish outcome", "failure reported, but the effect is present: a retry is advised against", discrepancy=second["discrepancy"], guidance=second["repeat_guidance"])
        # an incomplete trace never yields a success verdict, and says what would help
        status, inc = call("GET", f"/v1/intelligence/traces/{incomplete}/assurance?binding={binding['id']}")
        require(inc["observed_application_outcome"] in ("indeterminate", "failure_observed") and inc["evidence_completeness"]["proven_complete"] is False, "incomplete evidence is not a success")
        require(not orders.writes, "the product never wrote to the business system")
        status, evidence = call("GET", f"/v1/intelligence/traces/{false_success}/verification-evidence")
        require(len(evidence["items"]) == 1 and evidence["items"][0]["integrity"], "the verification read is stored as new, intact evidence")

        # ---- 7. ASSESS CHANGE IMPACT
        status, changes = call("GET", "/v1/intelligence/changes?service=payments")
        change = changes["changes"][0]
        observed = change["observed_impact"]
        require(change["from_version"] == "payments-1.4" and change["to_version"] == "payments-1.5", f"version change detected: {change['from_version']}->{change['to_version']}")
        require(observed["unit"] == "trace" and observed["causal_status"] == "not_established" and change["experimental_impact"]["status"] == "none_linked", "observational, not causal")
        say("7 change impact", "observed signal, separate from predicted and experimental impact", status=observed["status"], design=observed["design"],
            before=observed["before"], after=observed["after"], adjusted_risk_difference=observed["adjusted_risk_difference"], caveat=observed["caveat"],
            predicted_callers=[c["service"] for c in change["predicted_impact"]["callers"]], experimental=change["experimental_impact"]["status"],
            regression_cases=[(c["observed_outcome"], c["trace_id"][:8]) for c in change["regression_recommendation"]["cases"]])
        say("done", "end-to-end demonstration complete", seconds=round(time.time() - started, 1))

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"demo_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:12]}.json"
    with open(path, "x") as handle:
        json.dump({"transcript": TRANSCRIPT, "note": "local end-to-end demonstration with a local test double of a business system"}, handle, indent=1, default=str)
    print(f"transcript: {path}")


if __name__ == "__main__":
    main()
