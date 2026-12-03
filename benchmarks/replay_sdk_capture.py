"""Replay actual local SDK OTLP exports, preserving native protobuf semantics."""

import argparse
import json
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient
from google.protobuf.json_format import ParseDict
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from agentfabric.studio.api import create_app
from agentfabric.studio.auth import create_key, create_workspace
from agentfabric.studio.config import Settings
from agentfabric.studio.db import open_db


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--capture", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    exports = json.loads(args.capture.read_text())
    requests, traces = [], set()
    with tempfile.TemporaryDirectory(prefix="af-sdk-capture-") as directory:
        settings = Settings(data_dir=Path(directory), runner="disabled")
        conn = open_db(settings)
        workspace = create_workspace(conn, "sdk-capture")
        _, operator = create_key(conn, workspace, "operator", "capture")
        with TestClient(create_app(settings), raise_server_exceptions=False) as client:
            created = client.post("/v1/connections", json={"kind": "python_sdk", "name": "sdk"},
                                  headers={"Authorization": f"Bearer {operator}"})
            token = created.json()["ingest_token"]
            for export in exports:
                protobuf = ParseDict(export, ExportTraceServiceRequest()).SerializeToString()
                message = ExportTraceServiceRequest.FromString(protobuf)
                for rs in message.resource_spans:
                    for ss in rs.scope_spans:
                        for span in ss.spans:
                            traces.add(span.trace_id.hex())
                response = client.post("/v1/otlp/v1/traces", content=protobuf,
                                       headers={"Authorization": f"Bearer {token}",
                                                "Content-Type": "application/x-protobuf"})
                requests.append({"status": response.status_code,
                                 "accepted": int(response.headers.get("X-AgentFabric-Accepted-Spans", 0)),
                                 "rejected": int(response.headers.get("X-AgentFabric-Rejected-Spans", 0))})
            readbacks = {}
            for trace_id in sorted(traces):
                response = client.get(f"/v1/telemetry/traces/{trace_id}",
                                      headers={"Authorization": f"Bearer {operator}"})
                readbacks[trace_id] = {"status": response.status_code,
                                       "view": response.json() if response.status_code == 200 else None}
        conn.close()
    result = {"source": str(args.capture), "type": "actual local OpenTelemetry SDK capture; rule-model double",
              "requests": requests, "readbacks": readbacks}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({"exports": len(exports), "accepted_spans": sum(x["accepted"] for x in requests),
                      "readback_traces": len(readbacks),
                      "intact_traces": sum(x["view"] is not None and x["view"]["integrity_verified"] for x in readbacks.values())}))


if __name__ == "__main__":
    main()
