"""AgentFabric's local durable execution reference implementation."""

from .capabilities import LocalCapabilities
from .errors import (
    AgentFabricError, IdentityConflict, IntegrityError, InvalidTransition,
    RunNotFound, RuntimeBusy, ToolUnavailable, ValidationError,
)
from .runtime import Runtime, ToolContext, ToolRegistry

__all__ = [
    "LocalCapabilities", "Runtime", "ToolContext", "ToolRegistry", "AgentFabricError", "IdentityConflict",
    "IntegrityError", "InvalidTransition", "RunNotFound", "RuntimeBusy",
    "ToolUnavailable", "ValidationError",
]
__version__ = "0.1.0.dev0"
