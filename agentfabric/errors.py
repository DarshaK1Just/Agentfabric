"""Public, payload-safe failures raised by AgentFabric."""


class AgentFabricError(Exception):
    """Base class for expected runtime and contract failures."""


class ValidationError(AgentFabricError):
    """An input does not satisfy a public data contract."""


class IdentityConflict(AgentFabricError):
    """An existing run identity was submitted with different content."""


class IntegrityError(AgentFabricError):
    """Durable history, state, or a checkpoint is inconsistent."""


class RunNotFound(AgentFabricError):
    """The requested run identity does not exist."""


class RuntimeBusy(AgentFabricError):
    """The runtime cannot be used concurrently or reentrantly."""


class InvalidTransition(AgentFabricError):
    """An event is incompatible with the preceding run state."""


class ToolUnavailable(AgentFabricError):
    """The exact committed tool binding is unavailable."""
