"""AgentFabric Studio control plane (optional layer on top of the stdlib runtime).

The journal stays authoritative for governed executions. This package adds a
workspace-scoped HTTP control plane, durable jobs, independent verification and
evidence handling. It never introduces a second execution state machine.
"""

import agentfabric as _af

API_VERSION = "1"
# Bump when a fixture's behaviour changes; evidence is bound to this value.
FIXTURE_VERSION = "fixtures-2026.12.1"
RUNTIME_IDENTITY = f"agentfabric-runtime/{_af.__version__}"
