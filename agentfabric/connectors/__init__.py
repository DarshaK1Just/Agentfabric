"""Connector SDK: a versioned manifest contract plus the reusable primitives every integration needs.

Standard library only. A manifest *declares* what a connector can do; it never grants authority. Capability levels
(L1 Observe, L2 Correlate, L3 Verify, L4 Reproduce, L5 Govern) are claims that a deployment must grant separately.
"""
from .manifest import (CAPABILITY_LEVELS, CATEGORIES, MECHANISMS, SCHEMA_ID, ManifestError, manifest_digest, validate)

__all__ = ["CAPABILITY_LEVELS", "CATEGORIES", "MECHANISMS", "SCHEMA_ID", "ManifestError", "manifest_digest", "validate"]
