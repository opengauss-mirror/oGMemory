"""Shared account paths and index URI normalization."""

from collections.abc import Sequence

WRITE_OPERATIONS_DIR = ".write_operations"


def is_memory_root(parts: Sequence[str]) -> bool:
    """Match a user or agent memory root relative to the account."""
    return (
        len(parts) == 3
        and parts[0] in {"users", "agents"}
        and bool(parts[1])
        and parts[2] == "memories"
    )


def write_operation_path(parts: Sequence[str]) -> bool:
    """Match the receipt directory and its descendants under a memory root."""
    return len(parts) >= 4 and is_memory_root(parts[:3]) and parts[3] == WRITE_OPERATIONS_DIR


def strip_l2_suffix(uri: str) -> str:
    """Remove the index-only content suffix before canonical reads/dedup."""
    suffix = "/content.md"
    return uri[:-len(suffix)] if uri.endswith(suffix) else uri
