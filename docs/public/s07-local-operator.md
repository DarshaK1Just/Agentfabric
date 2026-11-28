# S07 local operator API v1

From this checkout run the following commands with a fresh work directory.

    python3 -m examples.durable_demo --work-dir /tmp/agentfabric-s07-demo
    python3 -m agentfabric.operator_api inspect --db /tmp/agentfabric-s07-demo/normal.db demo deterministic

In Python, construct OperatorClient(database) from agentfabric.operator_api and call
client.request("health", namespace, run_id). Each call launches a separate one-shot
server with private inherited stdin/stdout pipes. Use a trusted local installation
or checkout and a database under operator control. The trusted launcher selects the
database at startup. No network listener, socket file, credentials or persistent
connection is required.

The server accepts one UTF-8 JSON object terminated by EOF, up to 2048 bytes.
The exact fields are v (integer 1), op, namespace and run_id. S01 identifiers
are at most 128 ASCII characters. A response has v and either result or error.
health returns committed status and sequence. inspect also returns counts by step
status and the cancellation flag. Both validate the journal and latest checkpoint.
replay rebuilds from the complete journal, bypasses checkpoints and validates the
stored run projection. Responses omit identifiers, payloads, results, adapter
errors and paths. Status counts have fixed vocabulary. The SDK raises OperatorError
with a stable error code. The server allows three seconds per request. The SDK
kills and reaps a stalled child after four seconds.

Each request takes S01's nonblocking exclusive ownership lock and opens SQLite
with mode=ro. A live runtime yields busy. Retry after it releases ownership.
Replay observes committed intent exactly as recorded. Only an owning S01 runtime
can recover work, cancel a run or reconcile an effect. A hot journal requiring
SQLite recovery needs a writable S01 owner before inspection. invalid_state
covers unreadable SQLite state and failed history validation. Health describes a
run's durable state only. Worker liveness, spans and cross-host telemetry require
additional instrumentation.

This bounded S07 preparation covers S01. Full S07 remains open pending the S02
backend, authorized write semantics and deployment validation.
