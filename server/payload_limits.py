"""Shared MCP tool and resource payload limits."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

READ_TEXT_FIELDS = ("abstract", "overview", "content")
SEARCH_HIT_TEXT_FIELDS = ("abstract", "overview", "content_excerpt")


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


def _grounding_item_chars(source: Any) -> int:
    return len(json.dumps(source, ensure_ascii=False))


def bounded_grounding(sources: list, max_chars: int) -> tuple[list, int]:
    selected, used = [], 0
    for source in sources:
        cost = _grounding_item_chars(source)
        if used + cost > max_chars:
            break
        selected.append(source)
        used += cost
    return selected, used


def payload_text_chars(payload: Mapping[str, Any], text_fields: tuple[str, ...]) -> int:
    """Measure truncatable text and grounding chars with the same rules as payload truncation."""
    total = sum(len(payload[k]) for k in text_fields if isinstance(payload.get(k), str))
    if isinstance(payload.get("grounding"), list):
        total += sum(_grounding_item_chars(item) for item in payload["grounding"])
    return total


def mcp_response_chars(payload: Mapping[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, default=str))


def apply_feedback_id_budget(
    payload: dict[str, Any],
    response: dict[str, Any],
    response_limit: int,
    observation: Any | None,
    *,
    shrink: Callable[
        [dict[str, Any], dict[str, Any], int, Callable[[Mapping[str, Any]], int]],
        tuple[dict[str, Any] | None, set[int] | None],
    ],
) -> tuple[dict[str, Any], bool, int]:
    """Reserve serialized space for optional feedback IDs within response_limit; omit IDs if they cannot fit."""
    if not (observation and observation.include_feedback_ids()):
        return response, True, 0

    def _total(resp: Mapping[str, Any]) -> int:
        return mcp_response_chars(observation.with_placeholder_feedback_ids(resp))

    base_len = mcp_response_chars(response)
    initial_total = _total(response)
    if initial_total <= response_limit:
        return response, True, initial_total - base_len
    candidate, new_clipped = shrink(payload, response, response_limit, _total)
    if candidate is not None and (cand_total := _total(candidate)) <= response_limit:
        if new_clipped is not None:
            observation.clipped_hits.clear()
            observation.clipped_hits.update(new_clipped)
        return candidate, True, cand_total - mcp_response_chars(candidate)
    return response, False, 0
