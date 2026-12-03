"""Evaluate diagnosis and outcome assurance against the Ecosystem Lab v2 oracle (SYNTHETIC episodes, not production data).

The oracle is read only to *score*. The product sees OTLP traces; independent outcomes come from a separate stateful HTTP
provider process-object built from the oracle's provider state and read through the read-only connector contract. The
scenario-to-category map below was fixed before the first run and is not tuned to results.

Usage: python benchmarks/intelligence_eval.py LAB_SAMPLE_DIR [--per-scenario 40] [--seeds 1,2,3] [--out DIR]
"""
import argparse
import gzip
import json
import random
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Pre-registered, written before running: what a competent reader would call the failure class of each scenario.
CATEGORY = {
    "rate_limited": "tool_or_provider_failure", "upstream_timeout": "tool_or_provider_failure", "storage_unavailable": "tool_or_provider_failure",
    "dependency_error": "tool_or_provider_failure", "connection_reset": "infrastructure_or_resource", "resource_pressure": "infrastructure_or_resource",
    "queue_delay": "infrastructure_bottleneck", "noisy_neighbor": "infrastructure_bottleneck", "schema_drift": "schema_or_config_change",
    "version_mismatch": "schema_or_config_change", "auth_expired": "configuration_or_credential", "policy_denied": "policy_or_authorization",
    "defensive_alert": "policy_or_authorization", "cancelled": "client_cancellation", "stream_interrupted": "model_failure",
    "missing_telemetry": "missing_or_contradictory_telemetry", "late_telemetry": "missing_or_contradictory_telemetry",
    "clock_skew": "missing_or_contradictory_telemetry", "false_success": "partial_or_inconsistent_outcome",
    "partial_commit": "partial_or_inconsistent_outcome", "stale_data": "partial_or_inconsistent_outcome",
    "ambiguous_result": "partial_or_inconsistent_outcome", "duplicate_delivery": "partial_or_inconsistent_outcome",
    "healthy": None, "large_history": None,
}
TOKEN = "lab-provider-token"


def read_jsonl(path):
    with gzip.open(path, "rt") as handle:
        for line in handle:
            yield json.loads(line)


class Provider:
    """Independent stateful provider: a separate object with its own state, served over real HTTP, GET only."""

    def __init__(self, states):
        outer = states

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
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._send(401, {})
                if self.path == "/v1/account":
                    return self._send(200, {"account": {"id": "acct_lab"}, "mode": "synthetic"})
                if self.path.startswith("/v1/entities/"):
                    ident = self.path.rsplit("/", 1)[1]
                    return self._send(200, {"id": ident, "state": outer[ident]}) if ident in outer else self._send(404, {})
                self._send(404, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


def manifest():
    return {"schema": "agentfabric.connector/v1", "id": "lab.provider", "name": "Lab provider", "version": "1.0.0", "category": "business_application",
            "mechanism": "http", "source": {"origin": "custom", "license": "proprietary"}, "auth": {"scheme": "bearer"},
            "capabilities": {"L1": {"supported": True}, "L2": {"supported": True}, "L3": {"supported": True}},
            "health": {"method": "GET", "path": "/v1/account", "expect_status": [200], "requires_auth": True},
            "verification": {"read_only": True, "objects": {"entity": {"method": "GET", "path": "/v1/entities/{id}"}},
                             "authority": {"account_path": "/v1/account", "account_field": "account.id", "environment_field": "mode"}}}


def sample(lab, per_scenario, seed):
    by = defaultdict(list)
    oracle = {}
    for row in read_jsonl(lab / "oracle.jsonl.gz"):
        oracle[row["episode_id"]] = row
        by[row["scenario"]].append(row["episode_id"])
    rng = random.Random(seed)
    chosen = {}
    for scenario, ids in sorted(by.items()):
        for episode in rng.sample(ids, min(per_scenario, len(ids))):
            chosen[episode] = oracle[episode]
    return chosen


def run(lab, per_scenario, seed, workdir):
    from fastapi.testclient import TestClient
    from agentfabric.studio.api import create_app
    from agentfabric.studio.auth import create_key, create_workspace
    from agentfabric.studio.config import Settings
    from agentfabric.studio.db import open_db
    from agentfabric.studio.vault import generate_key

    chosen = sample(lab, per_scenario, seed)
    settings = Settings(data_dir=Path(workdir), artifact_store=f"file://{workdir}/store", secret_keys="k1:" + generate_key(), connector_allow_private=True,
                        rate_limits="read=6000000,write=6000000,ingest=6000000,workspace=60000000")  # evaluation deployment: the default per-key limiter would 429 the reads
    conn = open_db(settings)
    ws = create_workspace(conn, "lab")
    _, op = create_key(conn, ws, "operator", "op", permissions=["secrets"])
    client = TestClient(create_app(settings), raise_server_exceptions=False)
    auth = {"Authorization": f"Bearer {op}"}
    token = client.post("/v1/connections", json={"kind": "python_sdk", "name": "lab"}, headers=auth).json()["ingest_token"]
    # independent provider state comes from the oracle, held by a separate object the product can only read over HTTP
    provider = Provider({row["expected_provider_state"]["entity"]: row["expected_provider_state"]["state"] for row in chosen.values()})
    client.post("/v1/connectors/catalog/import", json={"entries": [manifest()]}, headers=auth)
    cid = client.post("/v1/connectors", json={"entry_id": "lab.provider", "name": "labprov", "base_url": provider.url, "credential": TOKEN},
                      headers=auth).json()["id"]
    for step in ("check",):
        client.post(f"/v1/connectors/{cid}/{step}", headers=auth)
    client.post(f"/v1/connectors/{cid}/grant", json={"level": "L2"}, headers=auth)
    client.post(f"/v1/connectors/{cid}/verify", headers=auth)
    client.post(f"/v1/connectors/{cid}/grant", json={"level": "L3"}, headers=auth)

    ingest_headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    started = time.perf_counter()
    for envelope in read_jsonl(lab / "otlp_traces.jsonl.gz"):
        trace = envelope["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["traceId"]
        if trace in chosen:
            response = client.post("/v1/otlp/v1/traces", content=json.dumps(envelope).encode(), headers=ingest_headers)
            assert response.status_code == 200, response.text
    ingest_s = time.perf_counter() - started

    predictions, started = {}, time.perf_counter()
    for episode in chosen:
        inv = client.get(f"/v1/intelligence/traces/{episode}/investigation", headers=auth)
        asr = client.get(f"/v1/intelligence/traces/{episode}/assurance", headers=auth,
                         params={"provider": "labprov", "object": "entity", "id_attribute": "business.entity.id", "field": "state", "expected": "succeeded"})
        predictions[episode] = {"investigation": inv.json() if inv.status_code == 200 else None, "assurance": asr.json() if asr.status_code == 200 else None,
                                "status": [inv.status_code, asr.status_code], "error": (inv.text[:200] if inv.status_code != 200 else None)}
    analysis_s = time.perf_counter() - started
    failed = Counter(tuple(p["status"]) for p in predictions.values() if p["status"] != [200, 200])
    if failed:  # never score a request the product did not answer
        raise RuntimeError(f"{sum(failed.values())} of {len(predictions)} episodes were not answered with 200: {dict(failed)}")
    provider.server.shutdown()
    return chosen, predictions, ingest_s, analysis_s


def ranked_services(prediction):
    out = []
    for h in (prediction["investigation"] or {}).get("hypotheses", []):
        if h.get("origin_service") and h["origin_service"] not in out:
            out.append(h["origin_service"])
    return out


def ranked_categories(prediction):
    out = []
    for h in (prediction["investigation"] or {}).get("hypotheses", []):
        if h["category"] not in out:
            out.append(h["category"])
    return out


def baseline_services(prediction):
    """What an ordinary trace viewer gives: the services of error spans in order of appearance, else the root service."""
    inv = prediction["investigation"] or {}
    names = [o["service"] for o in inv.get("error_origins", [])]
    return names or [s["service"] for s in inv.get("services", [])][:1]


def score(chosen, predictions):
    top1 = top3 = base1 = base3 = n_rc = 0
    cat = defaultdict(lambda: [0, 0, 0])  # scenario -> [n, top1, top3]
    cat_n = cat1 = cat3 = 0
    claims = Counter()
    misses = defaultdict(list)
    mismatch_by_scenario = defaultdict(Counter)
    unverified = 0
    healthy_clean = healthy_n = 0
    for episode, oracle in chosen.items():
        p = predictions[episode]
        inv = p["investigation"] or {}
        services = ranked_services(p)
        if oracle["root_cause_service"]:
            n_rc += 1
            top1 += bool(services[:1] == [oracle["root_cause_service"]])
            top3 += oracle["root_cause_service"] in services[:3]
            base = baseline_services(p)
            base1 += bool(base[:1] == [oracle["root_cause_service"]])
            base3 += oracle["root_cause_service"] in base[:3]
        expected = CATEGORY[oracle["scenario"]]
        cats = ranked_categories(p)
        if expected is None:
            healthy_n += 1
            healthy_clean += not cats
        else:
            cat[oracle["scenario"]][0] += 1
            cat[oracle["scenario"]][1] += bool(cats[:1] == [expected])
            cat[oracle["scenario"]][2] += expected in cats[:3]
            cat_n += 1
            if cats[:1] != [expected] and len(misses[oracle["scenario"]]) < 2:
                misses[oracle["scenario"]].append({"episode": episode, "expected": expected, "got": cats[:3], "verdict": inv.get("verdict"),
                                                   "hypotheses": [(h["category"], h["label"]) for h in inv.get("hypotheses", [])[:2]],
                                                   "spans": [(s["service"], s["spans"], s["errors"]) for s in inv.get("services", [])]})
            cat1 += bool(cats[:1] == [expected])
            cat3 += expected in cats[:3]
        a = p["assurance"] or {}
        predicted_mismatch = bool(a.get("discrepancy"))
        actual = bool(oracle["expected_report_mismatch"])
        claims[(predicted_mismatch, actual)] += 1
        mismatch_by_scenario[oracle["scenario"]]["predicted" if predicted_mismatch else "not_flagged"] += 1
        mismatch_by_scenario[oracle["scenario"]]["oracle_mismatch" if actual else "oracle_match"] += 1
        unverified += a.get("independent_outcome") == "unverified"
    tp, fp, fn, tn = claims[(True, True)], claims[(True, False)], claims[(False, True)], claims[(False, False)]
    return {
        "episodes": len(chosen),
        "root_cause_service": {"n": n_rc, "top1": round(top1 / n_rc, 4), "top3": round(top3 / n_rc, 4),
                               "baseline_first_error_service_top1": round(base1 / n_rc, 4), "baseline_top3": round(base3 / n_rc, 4)},
        "category": {"n": cat_n, "top1": round(cat1 / cat_n, 4), "top3": round(cat3 / cat_n, 4),
                     "per_scenario": {k: {"n": v[0], "top1": round(v[1] / v[0], 3), "top3": round(v[2] / v[0], 3)} for k, v in sorted(cat.items())}},
        "miss_examples": dict(misses),
        "healthy_no_false_diagnosis": {"n": healthy_n, "clean": healthy_clean},
        "report_mismatch_detection": {"tp": tp, "fp": fp, "fn": fn, "tn": tn,
                                      "precision": round(tp / (tp + fp), 4) if tp + fp else None, "recall": round(tp / (tp + fn), 4) if tp + fn else None,
                                      "unverified": unverified,
                                      "per_scenario": {k: dict(v) for k, v in sorted(mismatch_by_scenario.items()) if v["oracle_mismatch"] or v["predicted"]}},
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("lab")
    parser.add_argument("--per-scenario", type=int, default=40)
    parser.add_argument("--seeds", default="1,2,3")
    parser.add_argument("--out", default=str(Path(__file__).parent / "results"))
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    trials = []
    for seed in (int(s) for s in args.seeds.split(",")):
        with tempfile.TemporaryDirectory() as workdir:
            chosen, predictions, ingest_s, analysis_s = run(Path(args.lab), args.per_scenario, seed, workdir)
        result = score(chosen, predictions)
        result.update(seed=seed, ingest_seconds=round(ingest_s, 1), analysis_seconds=round(analysis_s, 1))
        trials.append(result)
        print(json.dumps({k: v for k, v in result.items() if k != "category"}))
        with open(out / f"intelligence_eval_seed{seed}.json", "w") as handle:
            json.dump({"result": result, "note": "synthetic Lab episodes; oracle used only for scoring"}, handle, indent=1)
    return trials


if __name__ == "__main__":
    main()
