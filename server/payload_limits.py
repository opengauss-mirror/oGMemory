"""Shared MCP tool and resource payload limits."""

import json
from typing import Any


def _configured_max_request_bytes(service: Any) -> int:
    value = int(getattr(service._cfg, "mcp_max_request_bytes", 1048576) or 1048576)
    return max(1, value)


def configured_max_response_chars(service: Any) -> int:
    value = int(getattr(service._cfg, "mcp_max_response_chars", 50000) or 50000)
    return max(1, min(value, 50000))


def validate_request_size(service: Any, payload: dict[str, Any]) -> None:
    max_bytes = _configured_max_request_bytes(service)
    encoded = json.dumps(payload, ensure_ascii=False, default=str, sort_keys=True).encode("utf-8")
    if len(encoded) > max_bytes:
        raise ValueError(f"MCP request exceeds mcp_max_request_bytes ({max_bytes})")


def bounded_grounding(sources: list, max_chars: int) -> tuple[list, int]:
    selected, used = [], 0
    for source in sources:
        cost = len(json.dumps(source, ensure_ascii=False))
        if used + cost > max_chars:
            break
        selected.append(source)
        used += cost
    return selected, used
