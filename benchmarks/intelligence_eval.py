"""Evaluate diagnosis and outcome assurance against the Ecosystem Lab v2 oracle (SYNTHETIC episodes, not production data).

Qualification protocol (docs/intelligence-qualification-campaign.md): revision-bound sealed run manifest, tenant-disjoint dev/validation/test
splits, append-only uniquely named raw results (exclusive create, never overwritten), the test split opened only against a frozen commit and
logged. Independent outcomes come from an approved, audited, read-only verification step per episode, never from a free provider read.
NOT YET EXECUTED against the stricter API: written during the benchmark window, to be run only after the host is released.

The oracle is read only to *score*. The product sees OTLP traces; independent outcomes come from a separate stateful HTTP
provider process-object built from the oracle's provider state and read through the read-only connector contract. The
scenario-to-category map below was fixed before the first run and is not tuned to results.

Usage: python benchmarks/intelligence_eval.py LAB_SAMPLE_DIR [--per-scenario 40] [--seeds 1,2,3] [--out DIR]
"""
import argparse
import gzip
import json
import os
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
        counter = {"n": 0}
        self.counter = counter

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
                counter["n"] += 1
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._send(401, {})
                if self.path == "/v1/account":
                    return self._send(200, {"account": {"id": "acct_lab"}, "mode": "synthetic"})
                if self.path == "/v1/metadata":
                    return self._send(200, {"items": [{"id": "lab-dataset", "kind": "evaluation_metadata"}]})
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
            "observe": {"method": "GET", "path": "/v1/metadata", "record": {"key": "$.id"}},
            "verification": {"read_only": True, "objects": {"entity": {"method": "GET", "path": "/v1/entities/{id}"}},
                             "authority": {"account_path": "/v1/account", "account_field": "account.id", "environment_field": "mode"}}}


import hashlib
import platform
import subprocess
import uuid
from datetime import datetime, timezone

REPO = Path(__file__).resolve().parents[1]
RESULTS = Path(__file__).parent / "results"
SPLITS = {"dev": range(0, 2), "validation": range(2, 4), "test": range(4, 10)}  # tenant buckets of 10, disjoint by construction


def split_of(tenant):
    """Tenant-disjoint split: every episode of a tenant is in one split, so near-duplicate episodes cannot leak across."""
    bucket = int(hashlib.sha256(tenant.encode()).hexdigest(), 16) % 10
    return next(name for name, buckets in SPLITS.items() if bucket in buckets)


def git(*args):
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True).stdout.strip()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def write_new(path, payload):
    """Exclusive create: a raw result file is never overwritten or edited. A rerun is a new file with a new run id."""
    with open(path, "x") as handle:
        json.dump(payload, handle, indent=1, sort_keys=True)
    with open(RESULTS / "SHA256SUMS.log", "a") as log:
        log.write(f"{sha256_file(path)}  {path.name}\n")


def sample(lab, per_scenario, seed, split):
    tenants = {row["episode_id"]: row["tenant"] for row in read_jsonl(lab / "episodes.jsonl.gz")}
    by, oracle = defaultdict(list), {}
    for row in read_jsonl(lab / "oracle.jsonl.gz"):
        if split != "all" and split_of(tenants[row["episode_id"]]) != split:
            continue
        oracle[row["episode_id"]] = row
        by[row["scenario"]].append(row["episode_id"])
    rng = random.Random(seed)
    chosen = {}
    for scenario, ids in sorted(by.items()):
        for episode in rng.sample(sorted(ids), min(per_scenario, len(ids))):
            chosen[episode] = oracle[episode]
    return chosen


def run(lab, per_scenario, seed, workdir, split):
    from fastapi.testclient import TestClient
    from agentfabric.studio.api import create_app
    from agentfabric.studio.auth import create_key, create_workspace
    from agentfabric.studio.config import Settings
    from agentfabric.studio.db import open_db
    from agentfabric.studio.vault import generate_key

    chosen = sample(lab, per_scenario, seed, split)
    settings = Settings(data_dir=Path(workdir), artifact_store=f"file://{workdir}/store", secret_keys="k1:" + generate_key(), connector_allow_private=True,
                        rate_limits="read=6000000,write=6000000,ingest=6000000,workspace=60000000")  # evaluation deployment: the default per-key limiter would 429 the reads
    conn = open_db(settings)
    ws = create_workspace(conn, "lab")
    _, op = create_key(conn, ws, "operator", "op", permissions=["secrets"])
    client = TestClient(create_app(settings), raise_server_exceptions=False)
    auth = {"Authorization": f"Bearer {op}"}

    def call(method, path, **kw):
        response = getattr(client, method)(path, headers=auth, **kw)
        return response

    token = call("post", "/v1/connections", json={"kind": "python_sdk", "name": "lab"}).json()["ingest_token"]
    provider = Provider({row["expected_provider_state"]["entity"]: row["expected_provider_state"]["state"] for row in chosen.values()})
    call("post", "/v1/connectors/catalog/import", json={"entries": [manifest()]})
    cid = call("post", "/v1/connectors", json={"entry_id": "lab.provider", "name": "labprov", "base_url": provider.url, "credential": TOKEN}).json()["id"]
    pulled = call("post", f"/v1/connectors/{cid}/pull")  # benign metadata only; never disclose oracle state
    assert pulled.status_code == 200, pulled.text
    level2 = call("post", f"/v1/connectors/{cid}/grant", json={"level": "L2"})
    assert level2.status_code == 200, level2.text
    verified = call("post", f"/v1/connectors/{cid}/verify")
    assert verified.status_code == 200, verified.text
    granted = call("post", f"/v1/connectors/{cid}/grant", json={"level": "L3"})
    assert granted.status_code == 200, granted.text
    binding = call("post", "/v1/intelligence/bindings", json={"name": "labbind", "connector_id": cid, "object": "entity", "id_attribute": "business.entity.id",
                                                                "field": "state", "expected": "succeeded"})
    assert binding.status_code == 201, binding.text
    binding_id = binding.json()["id"]

    ingest_headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    started = time.perf_counter()
    for envelope in read_jsonl(lab / "otlp_traces.jsonl.gz"):
        trace = envelope["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["traceId"]
        if trace in chosen:
            response = client.post("/v1/otlp/v1/traces", content=json.dumps(envelope).encode(), headers=ingest_headers)
            assert response.status_code == 200, response.text
    ingest_s = time.perf_counter() - started

    projected = {"complete": False}
    while not projected["complete"]:  # reads never project; an operator does, bounded, repeated until nothing is pending
        projected = call("post", "/v1/intelligence/project").json()

    def gap_view(episode):
        response = call("get", f"/v1/intelligence/traces/{episode}/evidence-gaps")
        if response.status_code != 200:
            return None
        body = response.json()
        return {"kinds": [g["kind"] for g in body["gaps"]], "blocks": sorted({b for g in body["gaps"] for b in g["blocks"]}),
                "abstained": bool((body.get("abstention") or {}).get("abstained")),
                "runnable_reads": sum(1 for s in body["plan"]["steps"] if s["action"] == "readonly_provider_read" and s["can_run"])}

    predictions, started = {}, time.perf_counter()
    for episode in chosen:
        statuses = {}
        inv = call("get", f"/v1/intelligence/traces/{episode}/investigation")
        statuses["investigation"] = inv.status_code
        before = gap_view(episode)
        t0 = time.perf_counter()
        plan = call("post", f"/v1/intelligence/traces/{episode}/verification-plans")
        statuses["plan"] = plan.status_code
        executed, verified = None, False
        if plan.status_code == 201:
            for step in plan.json()["plan"]["steps"]:
                if step["action"] == "readonly_provider_read" and step["can_run"]:
                    approved = call("post", f"/v1/intelligence/verification-plans/{plan.json()['plan']['plan_id']}/steps/{step['step_id']}/approve")
                    executed = call("post", f"/v1/intelligence/verification-plans/{plan.json()['plan']['plan_id']}/steps/{step['step_id']}/execute")
                    statuses["approve"], statuses["execute"] = approved.status_code, executed.status_code
                    verified = executed.status_code == 200
        verify_ms = (time.perf_counter() - t0) * 1000
        after = gap_view(episode)
        asr = call("get", f"/v1/intelligence/traces/{episode}/assurance", params={"binding": binding_id})
        statuses["assurance"] = asr.status_code
        predictions[episode] = {"investigation": inv.json() if inv.status_code == 200 else None, "assurance": asr.json() if asr.status_code == 200 else None,
                                "plan_status": plan.status_code, "plan_error": plan.json().get("error", {}).get("code") if plan.status_code != 201 else None,
                                "statuses": statuses, "gaps_before": before, "gaps_after": after, "verified": verified, "verify_ms": round(verify_ms, 2)}
    analysis_s = time.perf_counter() - started
    provider.server.shutdown()
    bad = Counter()
    for episode, p in predictions.items():
        s = p["statuses"]
        if s["investigation"] != 200 or s["assurance"] != 200:
            bad[(s["investigation"], s["assurance"])] += 1
        if s["plan"] not in (201, 409) or (s["plan"] == 409 and p["plan_error"] != "nothing_to_plan") or s.get("approve", 200) != 200 or s.get("execute", 200) != 200:
            bad[("plan/approve/execute", s["plan"], s.get("approve"), s.get("execute"))] += 1
    if bad:  # never score a request the product did not answer
        raise RuntimeError(f"{sum(bad.values())} of {len(predictions)} episodes were not answered as expected: {dict(bad)}")
    return chosen, predictions, ingest_s, analysis_s, {"provider_requests": provider.counter["n"]}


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


def top_strength(prediction):
    values = [h["strength"] for h in (prediction["investigation"] or {}).get("hypotheses", [])]
    return max(values) if values else None


def baselines(prediction):
    """Fixed before any run. B1 first error span's service (what a trace viewer shows); B2 service with the most error spans;
    B3 the service of the slowest non-root span; B4 the root service."""
    inv = prediction["investigation"] or {}
    services = inv.get("services", [])
    first_error = [o["service"] for o in inv.get("error_origins", [])][:1]
    most_errors = [s["service"] for s in sorted(services, key=lambda s: (-s["errors"], s["service"]))][:1] if any(s["errors"] for s in services) else []
    slowest = [s["service"] for s in sorted(services, key=lambda s: (-s["duration_ms"], s["service"]))][:1]
    root = [services[0]["service"]] if services else []
    return {"first_error_span": first_error, "most_error_spans": most_errors, "slowest_service": slowest, "root_service": root}


def percentile_ci(flags, resamples=2000, seed=7):
    """Bootstrap 95% interval of a mean over cases (cases, not spans, are the unit)."""
    if not flags:
        return None
    rng = random.Random(seed)
    n = len(flags)
    means = sorted(sum(flags[rng.randrange(n)] for _ in range(n)) / n for _ in range(resamples))
    return [round(means[int(0.025 * resamples)], 4), round(means[int(0.975 * resamples) - 1], 4)]


def score(chosen, predictions):
    n_rc = 0
    top1, top3 = [], []
    base = {k: [] for k in ("first_error_span", "most_error_spans", "slowest_service", "root_service")}
    cat = defaultdict(lambda: [0, 0, 0])
    cat1, cat3 = [], []
    claims = Counter()
    unverified = 0
    healthy_clean = healthy_n = 0
    misses = defaultdict(list)
    mismatch_by_scenario = defaultdict(Counter)
    answered, answered_correct, strengths = 0, 0, []
    for episode, oracle in chosen.items():
        p = predictions[episode]
        inv = p["investigation"] or {}
        services = ranked_services(p)
        if oracle["root_cause_service"]:
            n_rc += 1
            top1.append(int(services[:1] == [oracle["root_cause_service"]]))
            top3.append(int(oracle["root_cause_service"] in services[:3]))
            for name, got in baselines(p).items():
                base[name].append(int(got[:1] == [oracle["root_cause_service"]]))
            if services:
                answered += 1
                answered_correct += services[:1] == [oracle["root_cause_service"]]
                strengths.append((top_strength(p), int(services[:1] == [oracle["root_cause_service"]])))
        expected = CATEGORY[oracle["scenario"]]
        cats = ranked_categories(p)
        if expected is None:
            healthy_n += 1
            healthy_clean += not cats
        else:
            cat[oracle["scenario"]][0] += 1
            cat[oracle["scenario"]][1] += cats[:1] == [expected]
            cat[oracle["scenario"]][2] += expected in cats[:3]
            cat1.append(int(cats[:1] == [expected]))
            cat3.append(int(expected in cats[:3]))
            if cats[:1] != [expected] and len(misses[oracle["scenario"]]) < 2:
                misses[oracle["scenario"]].append({"episode": episode, "expected": expected, "got": cats[:3], "verdict": inv.get("verdict"),
                                                   "hypotheses": [(h["category"], h["label"]) for h in inv.get("hypotheses", [])[:2]]})
        a = p["assurance"] or {}
        predicted_mismatch = bool(a.get("discrepancy"))
        actual = bool(oracle["expected_report_mismatch"])
        claims[(predicted_mismatch, actual)] += 1
        mismatch_by_scenario[oracle["scenario"]]["predicted" if predicted_mismatch else "not_flagged"] += 1
        mismatch_by_scenario[oracle["scenario"]]["oracle_mismatch" if actual else "oracle_match"] += 1
        unverified += a.get("independent_outcome") == "unverified"
    tp, fp, fn, tn = claims[(True, True)], claims[(True, False)], claims[(False, True)], claims[(False, False)]
    risk_coverage = []
    for threshold in (0.0, 0.5, 0.7, 0.8, 0.9):  # empirical selective accuracy by rule strength; NOT a calibration claim
        kept = [c for s, c in strengths if s is not None and s >= threshold]
        risk_coverage.append({"min_strength": threshold, "coverage": round(len(kept) / n_rc, 4) if n_rc else None,
                              "accuracy_among_answered": round(sum(kept) / len(kept), 4) if kept else None})
    return {
        "episodes": len(chosen),
        "root_cause_service": {"n": n_rc, "top1": round(sum(top1) / n_rc, 4), "top1_ci95": percentile_ci(top1), "top3": round(sum(top3) / n_rc, 4),
                               "baselines_top1": {k: round(sum(v) / len(v), 4) for k, v in base.items() if v}, "coverage": round(answered / n_rc, 4),
                               "accuracy_among_answered": round(answered_correct / answered, 4) if answered else None, "risk_coverage_by_strength": risk_coverage,
                               "calibration": "no calibrated confidence is emitted; strengths are rule scores, so no ECE is reported"},
        "category": {"n": len(cat1), "top1": round(sum(cat1) / len(cat1), 4), "top1_ci95": percentile_ci(cat1), "top3": round(sum(cat3) / len(cat3), 4),
                     "per_scenario": {k: {"n": v[0], "top1": round(v[1] / v[0], 3), "top3": round(v[2] / v[0], 3)} for k, v in sorted(cat.items())}},
        "miss_examples": dict(misses),
        "healthy_no_false_diagnosis": {"n": healthy_n, "clean": healthy_clean},
        "report_mismatch_detection": {"tp": tp, "fp": fp, "fn": fn, "tn": tn, "precision": round(tp / (tp + fp), 4) if tp + fp else None,
                                      "recall": round(tp / (tp + fn), 4) if tp + fn else None, "unverified": unverified,
                                      "per_scenario": {k: dict(v) for k, v in sorted(mismatch_by_scenario.items()) if v["oracle_mismatch"] or v["predicted"]}},
    }


def pctl(values, q):
    values = sorted(values)
    return round(values[min(int(q * len(values)), len(values) - 1)], 2) if values else None


def verification_summary(chosen, predictions, extras):
    """Verification overhead, evidence-gap resolution and abstention quality. Gaps that only a human or time can resolve (missing spans,
    timestamps) are expected to remain; only gaps that a read-only step can resolve count toward the resolution rate."""
    verified = [p for p in predictions.values() if p["verified"]]
    ms = [p["verify_ms"] for p in verified]
    resolvable_before = [(e, p) for e, p in predictions.items() if p["gaps_before"] and "business_outcome" in p["gaps_before"]["blocks"] and p["gaps_before"]["runnable_reads"]]
    resolved = [e for e, p in resolvable_before if p["gaps_after"] is not None and "business_outcome" not in p["gaps_after"]["blocks"]]
    abstained = [e for e, p in predictions.items() if p["gaps_before"] and p["gaps_before"]["abstained"]]
    mismatch = {e for e, o in chosen.items() if o["expected_report_mismatch"]}
    kinds_before, kinds_after = Counter(), Counter()
    for p in predictions.values():
        kinds_before.update((p["gaps_before"] or {}).get("kinds", []))
        kinds_after.update((p["gaps_after"] or {}).get("kinds", []))
    flagged_verified = [e for e, p in predictions.items() if p["verified"] and (p["assurance"] or {}).get("discrepancy")]
    return {
        "episodes": len(predictions), "verified_episodes": len(verified), "verified_share": round(len(verified) / len(predictions), 4) if predictions else None,
        "verification_overhead_ms": {"mean": round(sum(ms) / len(ms), 2) if ms else None, "median": pctl(ms, 0.5), "p95": pctl(ms, 0.95),
                                     "note": "plan creation + approval + execution through the in-process API, not network latency to a real provider"},
        "provider_requests": extras["provider_requests"], "provider_requests_per_verified_episode": round(extras["provider_requests"] / len(verified), 2) if verified else None,
        "gap_resolution": {"episodes_with_resolvable_outcome_gap": len(resolvable_before), "resolved_after_verification": len(resolved),
                           "rate": round(len(resolved) / len(resolvable_before), 4) if resolvable_before else None,
                           "gap_kinds_before": dict(kinds_before), "gap_kinds_after": dict(kinds_after)},
        "abstention": {"abstained_episodes": len(abstained), "of_which_oracle_mismatch": sum(e in mismatch for e in abstained),
                       "oracle_mismatch_total": len(mismatch), "mismatch_episodes_verified": sum(1 for e in mismatch if predictions[e]["verified"]),
                       "flags_among_verified": len(flagged_verified), "flags_that_were_oracle_mismatch": sum(e in mismatch for e in flagged_verified),
                       "note": "abstaining costs recall (mismatches never verified) but never produces a false flag"},
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("lab")
    parser.add_argument("--per-scenario", type=int, default=40)
    parser.add_argument("--seeds", default="1,2,3")
    parser.add_argument("--split", choices=("dev", "validation", "test", "all"), default="dev")
    parser.add_argument("--freeze-commit", help="required for --split test: must equal the current commit, proving rules were frozen first")
    parser.add_argument("--allow-dirty", action="store_true", help="permit a dirty working tree; the run is then marked and not eligible for claims")
    parser.add_argument("--out", default=str(RESULTS))
    args = parser.parse_args()
    revision, dirty = git("rev-parse", "HEAD"), bool(git("status", "--porcelain"))
    if dirty and not args.allow_dirty:
        sys.exit("refusing to run on a dirty working tree (results must be bound to a commit); use --allow-dirty for a non-claim run")
    if args.split == "test" and args.freeze_commit != revision:
        sys.exit("the test split opens only with --freeze-commit equal to the current commit")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    lab = Path(args.lab)
    run_id = uuid.uuid4().hex[:12]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    from agentfabric.studio import db as studio_db
    manifest_doc = {"run_id": run_id, "started_utc": stamp, "split": args.split, "per_scenario": args.per_scenario, "seeds": args.seeds,
                    "backend_revision": revision, "working_tree_dirty": dirty, "claim_eligible": not dirty and args.split in ("validation", "test"),
                    "schema_version": len(studio_db.MIGRATIONS), "harness_sha256": sha256_file(__file__),
                    "inputs": {name: sha256_file(lab / name) for name in ("oracle.jsonl.gz", "episodes.jsonl.gz", "otlp_traces.jsonl.gz")},
                    "python": platform.python_version(), "platform": platform.platform(), "cpu_count": os.cpu_count(),
                    "category_map_sha256": hashlib.sha256(json.dumps(CATEGORY, sort_keys=True).encode()).hexdigest(),
                    "note": "synthetic Ecosystem Lab v2 episodes; the oracle is used only for scoring"}
    if args.split == "test":
        with open(out / "TEST_SPLIT_OPENED.log", "a") as log:
            log.write(f"{stamp} run={run_id} revision={revision} seeds={args.seeds}\n")
    write_new(out / f"intelligence_eval_{stamp}_{run_id}_manifest.json", manifest_doc)  # sealed before any episode is processed
    trials = []
    for seed in (int(s) for s in args.seeds.split(",")):
        with tempfile.TemporaryDirectory() as workdir:
            chosen, predictions, ingest_s, analysis_s, extras = run(lab, args.per_scenario, seed, workdir, args.split)
        result = score(chosen, predictions)
        result["verification"] = verification_summary(chosen, predictions, extras)
        result.update(seed=seed, ingest_seconds=round(ingest_s, 1), analysis_seconds=round(analysis_s, 1))
        trials.append(result)
        write_new(out / f"intelligence_eval_{stamp}_{run_id}_seed{seed}.json", {"run_id": run_id, "revision": revision, "result": result})
        print(json.dumps({k: v for k, v in result.items() if k not in ("category", "miss_examples")}))
    return trials


if __name__ == "__main__":
    main()
