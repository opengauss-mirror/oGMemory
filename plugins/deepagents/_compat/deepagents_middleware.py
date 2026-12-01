"""Deprecated compatibility shim for ``integrations.deepagents.middleware``."""

from __future__ import annotations

import warnings
from typing import Any

from plugins.deepagents import middleware as _middleware
from plugins.deepagents.middleware import OGMemoryMiddleware, TraceCaptureError

warnings.warn(
    "integrations.deepagents.middleware has moved to plugins.deepagents.middleware; "
    "update imports to 'plugins.deepagents.middleware'.",
    DeprecationWarning,
    stacklevel=2,
)

__all__ = ["OGMemoryMiddleware", "TraceCaptureError"]


def __getattr__(name: str) -> Any:
    return getattr(_middleware, name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_middleware)))
