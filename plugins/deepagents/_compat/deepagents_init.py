"""Deprecated compatibility shim for ``integrations.deepagents``."""

from __future__ import annotations

import warnings

from plugins.deepagents import OGMemoryMiddleware

warnings.warn(
    "integrations.deepagents has moved to plugins.deepagents; "
    "update imports to 'from plugins.deepagents import OGMemoryMiddleware'.",
    DeprecationWarning,
    stacklevel=2,
)

__all__ = ["OGMemoryMiddleware"]
