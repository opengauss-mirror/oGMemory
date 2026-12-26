"""Tool handlers for the oGMemory MCP adapter."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any, Protocol
from urllib.parse import quote, unquote

from billing.context import billing_scope, current_billing_context
from billing.models import MeterKey, QuotaExceededError
from core.errors import NodeNotFoundError
from core.models import RetrievedBlock
from core.resource_identity import ResourceIdentityError, normalize_posix_relative_path
from core.validation import validate_identity_segment
from core.write_contract import CLIENT_REQUEST_ID_MAX_LENGTH, normalize_client_request_id
from providers.token_tracker import request_usage_scope
from retrieval.identity import memory_unit_key
from retrieval.result_ranker import is_temporal_query
from server.mcp_resources import (
    MEMORY_TYPES,
    case_owner_fields,
    external_id_from_uri,
    external_to_internal_uri_candidates,
    internal_to_external_uri,
    iter_internal_uri_candidates,
    mcp_search_edit,
    parse_ogmemory_uri,
    public_type_from_internal,
    read_case_node,
    read_projected_node,
    render_resource,
    visible_memory_nodes,
)
from server.mcp_security import (
    CODE_EVIDENCE_UNTRUSTED_NOTICE,
    UNTRUSTED_DATA_NOTICE,
    build_mcp_context,
    is_not_found_or_not_visible_error,
    raise_not_found_or_not_visible,
    with_untrusted_data_notice,
)
from server.mcp_trace import (
    TraceCaptureResult,
    TraceRetryTarget,
    capture_write_trace_result,
    max_trace_retry_id,
    parse_trace_retry_request,
    trace_capture_fields,
    trace_retry_outcome_fields,
)
from server.recall_observation import RecallObservation
from service.evidence_lifecycle import ensure_sources_active
from skills.artifact import canonical_skill_uri

logger = logging.getLogger(__name__)


def _mcp_billing_service(service: Any):
    getter = getattr(service, "get_billing_service", None)
    return getter() if callable(getter) else None


def _billing_transport() -> str:
    active = current_billing_context()
    return active.transport if active is not None else "mcp"


def _mcp_billing_record(
    service: Any,
    ctx: Any,
    *,
    meter_key: str,
    stage: str,
    input_units: int = 1,
    unit_name: str = "call",
    idempotency_key: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    try:
        billing = _mcp_billing_service(service)
        if billing is not None:
            with billing_scope(ctx, transport=_billing_transport(), stage=stage):
                billing.record_operation(
                    meter_key=meter_key,
                    stage=stage,
                    ctx=ctx,
                    input_units=input_units,
                    unit_name=unit_name,
                    idempotency_key=idempotency_key,
                    metadata=metadata,
                )
    except Exception:
        logger.debug("MCP billing record failed", exc_info=True)


_FORBIDDEN_WRITE_FIELDS = {
    "type",
    "memory_type",
    "memory_id",
    "category",
    "context_type",
    "owner_space",
    "level",
    "metadata",
    "uri",
    "abstract",
    "overview",
    "owner_scope",
    "routing_key",
    "confidence",
    "when",
    "who",
    "where",
    "tool_stats",
    "evidence_quote",
    "attributed_speaker",
    "attribution_basis",
    "provenance_ids",
    "object_name",
    "scope_ref",
    "target_uri",
    "expected_version",
    "legacy_routing_key",
    "title",
    "complete_occurrence_context",
    "write_operation_id",
    "source_occurrence_id",
    "verified_routing_aliases",
    "verified_object_aliases",
    "source_contexts",
    "node_draft_indices",
    "node_reconciliation_group",
    "node_reconciliation_role",
}
_WRITE_ARGUMENT_FIELDS = {
    "session_id", "text", "messages", "agent_id", "client_request_id", "trace_request_id", "force_extract", "wait",
}
_REVIEWED_SKILL_NOTICE = (
    "This is a published Agent Skill from the oGMemory skill catalog. "
    "Activate it only when its description matches the current task."
)
_CODE_QUERY_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_]*"
_CODE_QUERY_NORMALIZERS = (
    (re.compile(rf"^function\s+({_CODE_QUERY_IDENTIFIER})$", re.IGNORECASE), "{symbol} function"),
    (re.compile(rf"^def\s+({_CODE_QUERY_IDENTIFIER})$", re.IGNORECASE), "{symbol} function"),
    (
        re.compile(rf"^async\s+function\s+({_CODE_QUERY_IDENTIFIER})$", re.IGNORECASE),
        "{symbol} async function",
    ),
    (
        re.compile(rf"^async\s+def\s+({_CODE_QUERY_IDENTIFIER})$", re.IGNORECASE),
        "{symbol} async function",
    ),
    (re.compile(rf"^type\s+({_CODE_QUERY_IDENTIFIER})$", re.IGNORECASE), "{symbol} type"),
)
_CODE_SEARCH_STATUSES = {
    "disabled",
    "ok",
    "zero_result",
    "partial_failure",
    "error",
}
_CODE_LOCATOR_WITH_LINES = re.compile(r"^(?P<path>.+):(?P<start>[1-9][0-9]*)-(?P<end>[1-9][0-9]*)$")
_CODE_RENDERED_LOCATOR_WITH_LINES = re.compile(
    r"^(?P<path>[^\r\n]+?) \(lines [1-9][0-9]*-[1-9][0-9]*\)"
    r"(?:(?: symbol| signature)=[^\r\n]*)*$"
)
_CODE_RENDERED_LOCATOR_QUALIFIERS = re.compile(
    r"^(?:(?:symbol|signature)=[^\r\n]*)(?: (?:symbol|signature)=[^\r\n]*)*$"
)
_SAFE_ROOT_SLUG = re.compile(r"[A-Za-z0-9._-]+")
_URI_OR_DRIVE_PREFIX = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_CODE_EXCERPT_CLIPPED_MARKER = "\n... [excerpt clipped] ..."
# Per-MCP-session memory of hits already rendered in full (path, lines and an
# excerpt digest only; no source text).  Bounded so idle sessions age out.
_SEEN_HITS_MAX_SESSIONS = 256
_SEEN_HITS_MAX_PER_SESSION = 2048
_SEEN_HITS: OrderedDict[tuple[str, str], set[tuple[str, str]]] = OrderedDict()
_SEEN_HITS_LOCK = threading.Lock()
# Edit results stay one line; only non-visible index states add a note.
_SEARCH_EDIT_REFRESH_NOTES = {
    "accepted": "applied; index refresh pending, searches may show old source until it completes",
    "failed": "applied; index refresh failed, searches may show old source; do not repeat this edit",
}


class SkillCatalogService(Protocol):
    @property
    def default_agent_id(self) -> str: ...

    @property
    def skill_search_scan_limit(self) -> int: ...

    def get_auth_service(self): ...

    def build_context(self, params, identity=None): ...

    def list_published_skills(self, ctx, *, limit: int, cursor: str | None): ...

    def read_published_skill(self, ctx, name: str, source: str | None = None): ...

    def list_skill_candidates(self, ctx, state: str | None = None): ...

    def add_managed_skill(self, ctx, data=None, **kwargs: Any): ...

    def update_managed_skill(self, ctx, name: str, data=None, **kwargs: Any): ...

    def delete_published_skill(self, ctx, name: str, source: str | None): ...


def list_memories(
    service: Any,
    *,
    limit: int = 100,
    cursor: str | None = None,
    session_id: str | None = None,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
) -> dict[str, Any]:
    """List a page of memory nodes visible to the current MCP identity."""

    if limit < 1 or limit > 500:
        raise ValueError("limit must be between 1 and 500")
    if cursor:
        parsed_cursor = parse_ogmemory_uri(cursor.partition("#")[0])
        if parsed_cursor.kind != "item" or parsed_cursor.memory_type == "skill":
            raise ValueError("cursor must reference an ogmemory:// memory item")

    _validate_request_size(
        service,
        {
            "limit": limit,
            "cursor": cursor,
            "session_id": session_id,
            "agent_id": agent_id,
        },
    )
    ctx = build_mcp_context(
        service,
        {"session_id": session_id, "agent_id": agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
        use_stdio_agent_default=True,
    )
    check_retrieval_quota(service, ctx)
    try:
        entries, has_more = _list_memory_node_entries_page(
            service,
            ctx,
            limit=limit,
            cursor=cursor,
        )
    except Exception as exc:
        raise_not_found_or_not_visible(exc)
        raise
    memories = [summary for _, summary in entries]
    payload = {
        "memories": memories,
        "count": len(memories),
        "truncated": has_more,
        "untrusted_data_notice": UNTRUSTED_DATA_NOTICE,
    }
    if has_more and memories:
        payload["next_cursor"] = _memory_list_cursor(entries[-1])
    payload = _truncate_memory_list_payload(
        payload, _configured_max_response_chars(service), entries
    )
    return record_retrieval_usage(service, ctx, payload, stage="mcp.list_memories")


def _list_memory_node_entries_page(
    service: Any,
    ctx: Any,
    *,
    limit: int,
    cursor: str | None,
) -> tuple[list[tuple[str, dict[str, Any]]], bool]:
    context_fs = service._get_context_fs()
    order_key = getattr(context_fs, "list_node_order_key", lambda uri: uri)
    candidates: list[tuple[str, dict[str, Any]]] = []
    fetch_limit = limit + 1
    cursor_key = _memory_list_cursor_key(context_fs, cursor, ctx)

    def append_nodes(base_uri: str, external_prefix: str) -> None:
        after_uri = None
        if cursor_key:
            if cursor_key.startswith(external_prefix):
                after_uri = f"{base_uri.rstrip('/')}/{cursor_key.removeprefix(external_prefix)}"
            elif cursor_key > external_prefix:
                return
        nodes = visible_memory_nodes(context_fs, base_uri, ctx, fetch_limit, after_uri=after_uri)
        for node in nodes:
            sort_key = external_prefix + order_key(node.uri).rsplit("/", 1)[-1]
            if cursor_key is None or sort_key > cursor_key:
                candidates.append((sort_key, _memory_node_summary(node)))

    for memory_type, spec in MEMORY_TYPES.items():
        if memory_type == "skill":
            continue
        if memory_type == "profile":
            internal_uri = f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/profile"
            external_uri = "ogmemory://memories/profile/self"
            if (cursor_key is None or external_uri > cursor_key) and context_fs.exists(
                internal_uri, ctx
            ):
                try:
                    node = ensure_sources_active(context_fs.read_node(internal_uri, ctx), context_fs, ctx)
                except NodeNotFoundError:
                    continue
                candidates.append((external_uri, _memory_node_summary(node)))
            continue
        if memory_type == "pattern":
            append_nodes(
                f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/patterns",
                "ogmemory://memories/pattern/",
            )
            if ctx.agent_id:
                append_nodes(
                    f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/memories/patterns",
                    "ogmemory://memories/pattern/agent/",
                )
            continue

        owner_id = ctx.agent_id if spec.owner == "agent" else ctx.user_id
        if not owner_id:
            continue
        owner_path = "agents" if spec.owner == "agent" else "users"
        append_nodes(
            f"ctx://{ctx.account_id}/{owner_path}/{owner_id}/memories/{spec.directory}",
            f"ogmemory://memories/{spec.public_type}/",
        )

    candidates.sort(key=lambda item: item[0])
    return candidates[:limit], len(candidates) > limit


def _memory_list_cursor_key(context_fs: Any, cursor: str | None, ctx: Any) -> str | None:
    if not cursor:
        return None
    public_cursor, separator, storage_hint = cursor.partition("#")
    cursor_uris = external_to_internal_uri_candidates(public_cursor, ctx)
    stored_cursor = cursor_uris[0]
    if separator:
        if not storage_hint.startswith("stored="):
            raise ValueError("Invalid memory list cursor")
        stored_name = unquote(storage_hint.removeprefix("stored="))
        if unquote(stored_name) != parse_ogmemory_uri(public_cursor).memory_id:
            raise ValueError("Invalid memory list cursor")
        stored_cursor = f"{stored_cursor.rsplit('/', 1)[0]}/{stored_name}"
    elif "%" in public_cursor.rsplit("/", 1)[-1]:
        stored_cursor = next(
            (uri for uri in iter_internal_uri_candidates(public_cursor, ctx, context_fs)
             if context_fs.exists(uri, ctx)),
            stored_cursor,
        )
    order_key = getattr(context_fs, "list_node_order_key", lambda uri: uri)
    cursor_key = public_cursor.rsplit("/", 1)[0] + "/" + order_key(stored_cursor).rsplit("/", 1)[-1]
    if public_cursor == "ogmemory://memories/profile/self":
        return public_cursor
    return cursor_key


def _memory_list_cursor(entry: tuple[str, dict[str, Any]]) -> str:
    sort_key, summary = entry
    public_uri = summary["uri"]
    stored_name = sort_key.rsplit("/", 1)[-1]
    if stored_name == unquote(public_uri.rsplit("/", 1)[-1]):
        return public_uri
    return f"{public_uri}#stored={quote(stored_name, safe='')}"


def _memory_node_summary(node: Any) -> dict[str, Any]:
    external_uri = internal_to_external_uri(node.uri, category=node.category)
    return {
        "uri": external_uri,
        "type": public_type_from_internal(node.category, node.uri),
        "id": external_id_from_uri(external_uri),
        **case_owner_fields(node.uri),
        "abstract": node.abstract,
        "updated_at": node.metadata.get("updated_at", ""),
        "has_content": bool(node.content) or bool(node.metadata.get("has_content")),
    }


def search_skills(
    service: SkillCatalogService,
    *,
    query: str,
    top_k: int = 5,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
) -> dict[str, Any]:
    """Search only the published Agent Skill catalog."""

    if not (query or "").strip():
        raise ValueError("query must not be empty")
    if top_k < 1 or top_k > 20:
        raise ValueError("top_k must be between 1 and 20")
    ctx = build_mcp_context(
        service,
        {"agent_id": agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
        use_stdio_agent_default=True,
    )
    if not ctx.agent_id:
        raise ValueError("agent_id is required to list skills")
    check_retrieval_quota(service, ctx, MeterKey.OP_MEMORY_SEARCH)
    rows, catalog_truncated = _all_published_skill_summaries(service, ctx)
    query_tokens = set(_search_tokens(query))
    for row in rows:
        haystack = set(_search_tokens(f"{row['name']} {row.get('description', '')}"))
        row["score"] = len(query_tokens & haystack) / max(1, len(query_tokens | haystack))
    skills = sorted(rows, key=lambda row: (-float(row["score"]), row["name"]))[:top_k]
    payload = {
        "query": query.strip(),
        "skills": skills,
        "truncated": catalog_truncated,
        "artifact_notice": _REVIEWED_SKILL_NOTICE,
    }
    return record_retrieval_usage(service, ctx, payload, stage="mcp.search_skills", meter_key=MeterKey.OP_MEMORY_SEARCH,
                                  unit_name="query", top_k=top_k, hits=len(skills))


def list_skills(
    service: SkillCatalogService,
    *,
    agent_id: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
    _bill_read: bool = True,
    _request_context: Any | None = None,
) -> dict[str, Any]:
    """List published Agent Skills without loading full SKILL.md bodies."""

    ctx = _request_context or build_mcp_context(
        service,
        {"agent_id": agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
        use_stdio_agent_default=True,
    )
    if not ctx.agent_id:
        raise ValueError("agent_id is required to list skills")
    if limit < 1 or limit > 100:
        raise ValueError("limit must be between 1 and 100")
    if _bill_read:
        check_retrieval_quota(service, ctx)
    payload = service.list_published_skills(ctx, limit=limit, cursor=cursor)
    for row in payload["skills"]:
        row["uri"] = canonical_skill_uri(row["name"], row.get("source"))
    if _bill_read:
        return record_retrieval_usage(service, ctx, payload, stage="mcp.list_skills")
    return payload


def read_skill(
    service: SkillCatalogService,
    *,
    name: str,
    source: str | None = None,
    include_files: bool = False,
    agent_id: str | None = None,
    max_chars: int = 50000,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
) -> dict[str, Any]:
    """Read one reviewed Agent Skill as a SKILL.md artifact."""

    if max_chars < 1 or max_chars > 50000:
        raise ValueError("max_chars must be between 1 and 50000")
    ctx = build_mcp_context(
        service,
        {"agent_id": agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
        use_stdio_agent_default=True,
    )
    if not ctx.agent_id:
        raise ValueError("agent_id is required to read skills")
    check_retrieval_quota(service, ctx)
    node = (
        service.read_published_skill(ctx, name)
        if source is None
        else service.read_published_skill(ctx, name, source=source)
    )
    resolved_source = "imported" if node.metadata.get("ogmemory_managed") else "generated"
    uri = canonical_skill_uri(name, resolved_source)
    content = node.content[:max_chars]
    result = {
        "name": name,
        "description": node.abstract,
        "uri": uri,
        "source": resolved_source,
        "content": content,
        "truncated": len(node.content) > len(content),
        "artifact_type": "agent_skill",
        "review_status": "published",
        "artifact_notice": _REVIEWED_SKILL_NOTICE,
    }
    if include_files and resolved_source == "imported":
        from skills.management import (
            ManagedSkill,
            deserialize_package_file,
            package_file_manifest,
        )

        package = ManagedSkill(
            name=name,
            description=node.abstract,
            content=node.content,
            files=tuple(
                deserialize_package_file(record)
                for record in node.metadata.get("package_files") or []
            ),
        )
        result["files"] = package_file_manifest(package, source="imported")
    return record_retrieval_usage(service, ctx, result, stage="mcp.read_skill", skill_name=name, source=resolved_source)


def list_skill_candidates(
    service: SkillCatalogService,
    *,
    state: str | None = None,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
) -> dict[str, Any]:
    """List candidate summaries; candidate trace bodies are never returned."""

    if state and state not in {"accumulating", "held"}:
        raise ValueError("state must be one of: accumulating, held")
    ctx = build_mcp_context(
        service,
        {"agent_id": agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
        use_stdio_agent_default=True,
    )
    if not ctx.agent_id:
        raise ValueError("agent_id is required to list skill candidates")
    candidates = service.list_skill_candidates(ctx, state=state)
    return {"candidates": candidates}


def install_skill(
    service: SkillCatalogService,
    *,
    data: str | dict[str, Any] | None = None,
    archive_base64: str | None = None,
    path: str | None = None,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
) -> dict[str, Any]:
    """Install an imported Agent Skill package."""

    _validate_request_size(
        service,
        {
            "data": data,
            "archive_base64": archive_base64,
            "path": path,
            "agent_id": agent_id,
        },
    )
    ctx = build_mcp_context(
        service,
        {"agent_id": agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
        use_stdio_agent_default=True,
    )
    if path is not None and not allow_stdio_env_auth:
        raise PermissionError("Skill path imports require trusted stdio; use data or archive_base64")
    return service.add_managed_skill(
        ctx,
        data,
        archive_base64=archive_base64,
        path=path,
    )


def update_skill(
    service: SkillCatalogService,
    *,
    name: str,
    data: str | dict[str, Any] | None = None,
    archive_base64: str | None = None,
    path: str | None = None,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
) -> dict[str, Any]:
    """Replace an imported Agent Skill package."""

    _validate_request_size(
        service,
        {
            "name": name,
            "data": data,
            "archive_base64": archive_base64,
            "path": path,
            "agent_id": agent_id,
        },
    )
    ctx = build_mcp_context(
        service,
        {"agent_id": agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
        use_stdio_agent_default=True,
    )
    if path is not None and not allow_stdio_env_auth:
        raise PermissionError("Skill path imports require trusted stdio; use data or archive_base64")
    return service.update_managed_skill(
        ctx,
        name,
        data,
        archive_base64=archive_base64,
        path=path,
    )


def delete_skill(
    service: SkillCatalogService,
    *,
    name: str,
    source: str,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
) -> dict[str, Any]:
    """Delete one published Agent Skill from the selected source."""

    _validate_request_size(
        service,
        {"name": name, "source": source, "agent_id": agent_id},
    )
    ctx = build_mcp_context(
        service,
        {"agent_id": agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
        use_stdio_agent_default=True,
    )
    with billing_scope(ctx, transport=_billing_transport(), stage="mcp.delete_skill"):
        return service.delete_published_skill(ctx, name, source=source)


def _all_published_skill_summaries(
    service: SkillCatalogService, ctx: Any
) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    cursor = None
    scan_limit = service.skill_search_scan_limit
    while True:
        page = list_skills(
            service, limit=min(100, scan_limit - len(rows)), cursor=cursor, _bill_read=False, _request_context=ctx
        )
        rows.extend(page["skills"])
        if len(rows) >= scan_limit:
            return rows[:scan_limit], bool(page.get("truncated"))
        if not page.get("truncated"):
            return rows, False
        next_cursor = page.get("next_cursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
            raise RuntimeError("skill catalog returned an invalid pagination cursor")
        cursor = next_cursor


def _search_tokens(value: str) -> list[str]:
    import re

    lowered = value.casefold()
    words = re.findall(r"[^\W_]{2,}", lowered, flags=re.UNICODE)
    cjk_runs = re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]+", lowered)
    cjk_bigrams = [
        run[index:index + 2]
        for run in cjk_runs
        for index in range(max(1, len(run) - 1))
    ]
    return words + cjk_bigrams


def search_code(
    service: Any,
    *,
    query: str,
    scope: Mapping[str, Any] | None = None,
    budget: Mapping[str, Any] | None = None,
    include_seen: bool = False,
    session_id: str | None = None,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
) -> dict[str, Any] | str:
    if not (query or "").strip():
        raise ValueError("query must not be empty")
    if scope is not None and not isinstance(scope, Mapping):
        raise ValueError("scope must be a mapping")
    if budget is not None and not isinstance(budget, Mapping):
        raise ValueError("budget must be a mapping")
    _validate_request_size(
        service,
        {
            "query": query,
            "scope": scope,
            "budget": budget,
            "session_id": session_id,
            "agent_id": agent_id,
        },
    )
    ctx = build_mcp_context(
        service,
        {"session_id": session_id, "agent_id": agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
    )
    normalized_query = _canonical_code_query(query)
    request = {
        "query": normalized_query,
        "scope": dict(scope or {}),
        "budget": _code_search_budget_for_response(service, budget),
        "_ctx": ctx,
    }
    with billing_scope(ctx, transport="mcp"):
        outcome = service.search_code_resources(request)
    result = _public_result_mapping(outcome, operation="code search")
    # search-edit shows workspace-relative paths; its edit tool takes
    # those paths directly, so no caller needs root-qualified edit_target.
    compact = mcp_search_edit(service._cfg)
    return _render_code_search_result(
        result,
        query=normalized_query,
        max_chars=_configured_max_response_chars(service),
        compact=compact,
        include_seen=include_seen,
        seen_hits=(
            _seen_hits_for_session(getattr(ctx, "account_id", ""), transport_headers)
            if compact else None
        ),
    )


def _serialized_chars(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, default=str, sort_keys=True))


def _resize_original_output_recovery(
    payload: dict[str, Any],
    keep_chars: int,
) -> dict[str, Any]:
    result = dict(payload)
    original = result.get("original")
    if not isinstance(original, str):
        raise RuntimeError("original-output recovery returned an invalid result")
    bounded_original = original[:max(0, keep_chars)]
    truncated = bool(result.get("truncated")) or len(bounded_original) < len(original)
    result["original"] = bounded_original
    result["returned_chars"] = len(bounded_original)
    result["truncated"] = truncated

    diagnostics = result.get("diagnostics")
    if isinstance(diagnostics, Mapping):
        bounded_diagnostics = dict(diagnostics)
        bounded_diagnostics["output_chars"] = len(bounded_original)
        bounded_diagnostics["truncated"] = truncated
        result["diagnostics"] = bounded_diagnostics
    return result


def _bound_original_output_recovery_response(
    payload: dict[str, Any],
    max_chars: int,
) -> dict[str, Any]:
    result = with_untrusted_data_notice(payload)
    if _serialized_chars(result) <= max_chars:
        return result

    original = result.get("original")
    if not isinstance(original, str):
        raise ValueError(
            "original-output recovery response limit is too small for response envelope"
        )
    empty = _resize_original_output_recovery(result, 0)
    if _serialized_chars(empty) > max_chars:
        raise ValueError(
            "original-output recovery response limit is too small for response envelope"
        )

    low, high = 0, len(original)
    while low < high:
        middle = (low + high + 1) // 2
        candidate = _resize_original_output_recovery(result, middle)
        if _serialized_chars(candidate) <= max_chars:
            low = middle
        else:
            high = middle - 1
    return _resize_original_output_recovery(result, low)


def _truncate_content_record(row: dict[str, Any], keep_chars: int) -> dict[str, Any]:
    import hashlib

    result = dict(row)
    original = str(result.get("content", ""))
    keep_chars = max(0, keep_chars)
    original_offset = int(
        result.get("actual_offset_bytes", result.get("offset_bytes", 0)) or 0
    )
    start_char = 0
    if keep_chars < len(original) and "match_offset_bytes" in result:
        encoded_original = original.encode("utf-8")
        relative_match = int(result.get("match_offset_bytes", original_offset)) - original_offset
        relative_match = max(0, min(len(encoded_original), relative_match))
        while (
            relative_match > 0
            and relative_match < len(encoded_original)
            and encoded_original[relative_match] & 0xC0 == 0x80
        ):
            relative_match -= 1
        match_start = len(encoded_original[:relative_match].decode("utf-8"))
        match_length_bytes = max(1, int(result.get("match_length_bytes", 1) or 1))
        match_end_bytes = min(len(encoded_original), relative_match + match_length_bytes)
        while (
            match_end_bytes > 0
            and match_end_bytes < len(encoded_original)
            and encoded_original[match_end_bytes] & 0xC0 == 0x80
        ):
            match_end_bytes -= 1
        match_end = max(
            match_start + 1,
            len(encoded_original[:match_end_bytes].decode("utf-8")),
        )
        match_chars = max(1, match_end - match_start)
        if keep_chars >= match_chars:
            available = keep_chars - match_chars
            start_char = max(0, match_start - available // 2)
            start_char = min(start_char, max(0, len(original) - keep_chars))
        else:
            start_char = match_start
    content = original[start_char:start_char + keep_chars]
    encoded = content.encode("utf-8")
    offset = original_offset + len(original[:start_char].encode("utf-8"))
    result["content"] = content
    if "offset_bytes" in result:
        result["offset_bytes"] = offset
    if "actual_offset_bytes" in result:
        result["actual_offset_bytes"] = offset
    if "actual_length_bytes" in result:
        result["actual_length_bytes"] = len(encoded)
    if "next_offset_bytes" in result:
        result["next_offset_bytes"] = offset + len(encoded)
    if "decoded_chars" in result:
        result["decoded_chars"] = len(content)
    if "content_sha256" in result:
        result["content_sha256"] = hashlib.sha256(encoded).hexdigest()
    if "chunk_sha256" in result:
        result["chunk_sha256"] = hashlib.sha256(encoded).hexdigest()
    if "eof" in result and keep_chars < len(original):
        result["eof"] = False
    if "fragment_complete" in result and keep_chars < len(original):
        result["fragment_complete"] = False
        empty_sha = hashlib.sha256(b"").hexdigest()
        if "context_before" in result:
            result["context_before"] = ""
            result["context_before_offset_bytes"] = offset
            result["context_before_sha256"] = empty_sha
        if "context_after" in result:
            result["context_after"] = ""
            result["context_after_offset_bytes"] = offset + len(encoded)
            result["context_after_sha256"] = empty_sha
    if "returned_chars" in result:
        result["returned_chars"] = (
            len(content)
            + len(str(result.get("context_before", "")))
            + len(str(result.get("context_after", "")))
        )
    total_bytes = result.get("total_bytes")
    next_offset = result.get("next_offset_bytes")
    if isinstance(total_bytes, int) and isinstance(next_offset, int):
        remaining_bytes = max(0, total_bytes - next_offset)
        continuation_required = remaining_bytes > 0 and not bool(result.get("eof"))
        result["continuation_required"] = continuation_required
        result["remaining_bytes"] = remaining_bytes
        result["next_request"] = (
            {
                "offset_bytes": next_offset,
                "length_bytes": min(
                    remaining_bytes,
                    max(1, int(result.get("actual_length_bytes", 0) or 1)),
                ),
            }
            if continuation_required else None
        )
    return result


def bound_tool_result_read_response(
    payload: dict[str, Any],
    max_chars: int,
) -> dict[str, Any]:
    if _serialized_chars(payload) <= max_chars:
        return payload
    content = payload.get("content")
    if not isinstance(content, str):
        raise ValueError("tool-result response limit is too small for artifact metadata")
    empty = _truncate_content_record(payload, 0)
    if _serialized_chars(empty) > max_chars:
        raise ValueError("tool-result response limit is too small for artifact envelope")
    low, high = 0, len(content)
    while low < high:
        middle = (low + high + 1) // 2
        if _serialized_chars(_truncate_content_record(payload, middle)) <= max_chars:
            low = middle
        else:
            high = middle - 1
    return _truncate_content_record(payload, low)


def bound_tool_result_collection_response(
    payload: dict[str, Any],
    key: str,
    max_chars: int,
) -> dict[str, Any]:
    if _serialized_chars(payload) <= max_chars:
        return payload
    items = list(payload.get(key, []) or [])
    result = dict(payload)
    result[key] = []
    result["truncated"] = True
    if _serialized_chars(result) > max_chars:
        raise ValueError("tool-result response limit is too small for response metadata")

    for item in items:
        row = dict(item)
        candidate = dict(result)
        candidate[key] = [*result[key], row]
        if _serialized_chars(candidate) <= max_chars:
            result = candidate
            continue
        content = row.get("content")
        if isinstance(content, str):
            low, high = 0, len(content)
            fitted = None
            while low <= high:
                middle = (low + high) // 2
                bounded_row = _truncate_content_record(row, middle)
                candidate = dict(result)
                candidate[key] = [*result[key], bounded_row]
                if _serialized_chars(candidate) <= max_chars:
                    fitted = candidate
                    low = middle + 1
                else:
                    high = middle - 1
            if fitted is not None and fitted[key][-1].get("content"):
                result = fitted
        break

    if key == "artifacts" and items:
        if not result[key]:
            raise ValueError("tool-result response limit is too small for one artifact summary")
        result["next_cursor"] = result[key][-1].get("artifact_id")
    return result


def list_tool_result_artifacts(
    service: Any,
    *,
    session_id: str,
    agent_id: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
) -> dict[str, Any]:
    """List metadata for verified artifacts owned by one complete session tuple."""
    if not session_id:
        raise ValueError("session_id is required")
    ctx = build_mcp_context(
        service,
        {"session_id": session_id, "agent_id": agent_id or service.default_agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
    )
    payload = service.list_tool_result_artifacts({
        "sessionId": session_id,
        "limit": limit,
        "cursor": cursor,
        "_ctx": ctx,
    })
    payload = {
        "_ogmemory_artifact_list_source": True,
        "schema_version": 1,
        "source_tool": "list_tool_result_artifacts",
        "truncated": False,
        "next_cursor": None,
        **payload,
    }
    max_chars = _configured_max_response_chars(service)
    effective_limit = max_chars
    while effective_limit > 0:
        bounded = bound_tool_result_collection_response(
            payload,
            "artifacts",
            effective_limit,
        )
        attested = service.attest_tool_result_source(bounded, ctx)
        overflow = _serialized_chars(attested) - max_chars
        if overflow <= 0:
            return attested
        effective_limit -= overflow
    raise ValueError("tool-result response limit is too small for list attestation")


def read_tool_result_artifact(
    service: Any,
    *,
    session_id: str,
    ref: str,
    offset_bytes: int = 0,
    length_bytes: int | None = None,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
) -> dict[str, Any]:
    """Read one bounded UTF-8 byte range.

    A transport response can be shorter than ``length_bytes``.  Callers must
    inspect ``continuation_required``/``eof`` and, while continuation is
    required, repeat the read using ``next_request.offset_bytes`` and
    ``next_request.length_bytes`` before answering from the complete Artifact.
    """
    if not session_id:
        raise ValueError("session_id is required")
    max_chars = _configured_max_response_chars(service)
    resolved_length = (
        int(service._cfg.tool_result_read_default_bytes)
        if length_bytes is None
        else length_bytes
    )
    if resolved_length < 1:
        raise ValueError("length_bytes must be positive")
    # A byte limit also bounds decoded Unicode characters and response size.
    resolved_length = min(resolved_length, max_chars)
    ctx = build_mcp_context(
        service,
        {"session_id": session_id, "agent_id": agent_id or service.default_agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
    )
    payload = service.read_tool_result_artifact({
        "sessionId": session_id,
        "ref": ref,
        "offset_bytes": offset_bytes,
        "length_bytes": resolved_length,
        "_ctx": ctx,
    })
    bounded = bound_tool_result_read_response(payload, max_chars)
    return service.attest_tool_result_source(bounded, ctx)


def search_tool_result_artifacts(
    service: Any,
    *,
    session_id: str,
    query: str,
    top_k: int = 5,
    max_chars: int = 20_000,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
) -> dict[str, Any]:
    """Return bounded exact lines, objects, rows, functions, or short paragraphs.

    Call this only when the stub and existing assistant analysis do not contain
    the required exact fact.  Use ``read_tool_result_artifact`` only if these
    precise fragments are still insufficient; never guess missing identifiers,
    numbers, status codes, errors, counts, or ordering.
    """
    if not session_id:
        raise ValueError("session_id is required")
    if not query.strip():
        raise ValueError("query must not be empty")
    if top_k < 1 or top_k > 20:
        raise ValueError("top_k must be between 1 and 20")
    response_limit = _configured_max_response_chars(service)
    ctx = build_mcp_context(
        service,
        {"session_id": session_id, "agent_id": agent_id or service.default_agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
    )
    payload = service.search_tool_result_artifacts({
        "sessionId": session_id,
        "query": query,
        "top_k": top_k,
        "max_chars": min(max(1, max_chars), response_limit),
        "_ctx": ctx,
    })
    bounded = bound_tool_result_collection_response(payload, "results", response_limit)
    bounded["results"] = [
        service.attest_tool_result_source(row, ctx)
        for row in bounded.get("results", [])
    ]
    return bounded


def query_memory(
    service: Any,
    *,
    query: str,
    types: list[str] | None = None,
    top_k: int = 5,
    score_threshold: float | None = None,
    use_scene: bool | None = None,
    session_id: str | None = None,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
    run_id: str | None = None,
    attempt_id: str | None = None,
    include_feedback_ids: bool = False,
    request_context: Any | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    if not (query or "").strip():
        raise ValueError("query must not be empty")
    if top_k < 1 or top_k > 20:
        raise ValueError("top_k must be between 1 and 20")

    if use_scene is not None and not isinstance(use_scene, bool):
        raise ValueError("use_scene must be boolean")
    requested_types = list(dict.fromkeys(types or MEMORY_TYPES))
    unknown = sorted(t for t in requested_types if t not in MEMORY_TYPES)
    if unknown:
        raise ValueError(f"Unknown memory types: {', '.join(unknown)}")
    feedback_params = dict(run_id=run_id, attempt_id=attempt_id,
                           include_feedback_ids=include_feedback_ids)
    _validate_request_size(
        service,
        {
            **{k: v for k, v in feedback_params.items() if v},
            "query": query,
            "types": requested_types,
            "top_k": top_k,
            "score_threshold": score_threshold,
            "session_id": session_id,
            "agent_id": agent_id,
        },
    )

    arguments = {"session_id": session_id, "agent_id": agent_id}
    ctx = request_context or build_mcp_context(
        service,
        arguments,
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
    )
    check_quota = getattr(service, "_billing_check_quota", None)
    if callable(check_quota):
        check_quota(ctx, MeterKey.OP_MEMORY_SEARCH)
    active_billing = current_billing_context()
    transport = active_billing.transport if active_billing else "mcp"
    stage = "memory_query"
    categories = list(dict.fromkeys(MEMORY_TYPES[t].internal_category for t in requested_types))
    search_top_k = _internal_search_top_k(service, query, top_k)
    use_agfs = getattr(getattr(service, "_cfg", None), "retrieval_mode", "default") == "vector_free"
    type_filters = {}
    if (use_agfs and types) or any(
        spec.internal_category in categories and name not in requested_types
        for name, spec in MEMORY_TYPES.items()
    ):
        type_filters["memory_directories"] = sorted({MEMORY_TYPES[t].directory for t in requested_types})

    observation = RecallObservation.start(service, ctx, "mcp_search", query, feedback_params)
    try:
        from fs.sql_adapter.pool import psycopg2
        from fs.sql_adapter.session_mutation import active_session_guard
        for attempt in range(2):
            try:
                with request_usage_scope(ctx), billing_scope(ctx, transport=transport, stage=stage):
                    result = service.get_read_api().search_memory(
                        query.strip(),
                        ctx,
                        top_k=search_top_k,
                        final_top_k=top_k,
                        categories=categories,
                        score_threshold=score_threshold,
                        include_debug=False,
                        fill_content_for_top_k=min(top_k, 3),
                        **type_filters,
                        **({"use_scene": use_scene} if use_scene is not None else {}),
                        **({"_include_message_evidence": not types}
                           if getattr(getattr(service, "_cfg", None), "evidence_enabled", False) is True else {}),
                    )
                break
            except Exception as exc:
                connection_error = psycopg2 is not None and isinstance(
                    exc, (psycopg2.InterfaceError, psycopg2.OperationalError)
                ) and (not getattr(exc, "pgcode", None) or exc.pgcode.startswith("08")
                       or exc.pgcode in {"57P01", "57P02", "57P03"})
                if not connection_error or active_session_guard() is not None:
                    raise
                if attempt:
                    raise RuntimeError(
                        "Memory query failed: database connection unavailable after one retry; "
                        "this does not mean the memory is absent."
                    ) from exc
                logger.warning("MCP memory query lost its database connection; retrying once")

    except Exception as exc:
        recorder = getattr(service, "record_retrieval_metric", None)
        if callable(recorder):
            try:
                recorder(
                    ctx,
                    request_id="",
                    duration_ms=(time.perf_counter() - started) * 1000,
                    scores=[],
                    categories=requested_types,
                    rerank_used=bool(getattr(getattr(service, "_cfg", None), "retrieval_global_result_rerank_enabled", False)),
                    failed=True,
                )
            except Exception:
                logger.debug("retrieval monitoring record failed", exc_info=True)
        if observation:
            observation.failure(exc)
            observation.save(None)
        raise_not_found_or_not_visible(exc)
        raise

    public_hits = []
    hits = []
    for index, hit in enumerate(result.hits):
        try:
            row = _hit_to_public(hit)
        except ValueError:
            if observation:
                observation.search_exclusions[index] = "mapping_failed"
            continue
        if requested_types and row["type"] not in requested_types:
            if observation:
                observation.search_exclusions[index] = "type_filter"
            continue
        hits.append(row)
        if observation:
            public_hits.append((index, hit))
        if len(hits) == top_k:
            if observation:
                observation.search_exclusions.update(dict.fromkeys(range(index + 1, len(result.hits)), "top_k"))
            break

    payload = {
        "request_id": result.request_id,
        "query": result.query or query,
        "hits": hits,
        "untrusted_data_notice": UNTRUSTED_DATA_NOTICE,
    }
    if use_agfs or result.partial:
        payload["retrieval"] = {"mode": "vector_free" if use_agfs else "default",
                                "status": "partial" if result.partial else "complete"}
    response_limit = _configured_max_response_chars(service)
    base_response = _truncate_query_payload(payload, response_limit, clipped=observation.clipped_hits if observation else None)
    candidate_response, emit_feedback_ids, reserved_overhead = _apply_feedback_id_budget(
        payload, base_response, response_limit, observation, shrink=_shrink_search_for_feedback_ids,
    )
    evidence = getattr(result, "message_evidence", None)
    if candidate_response is base_response and reserved_overhead and evidence:
        candidate_response = dict(base_response)
    _attach_message_evidence(candidate_response, evidence, response_limit, reserved_overhead)
    recorder = getattr(service, "record_retrieval_metric", None)
    if callable(recorder):
        try:
            recorder(
                ctx,
                request_id=result.request_id,
                duration_ms=(time.perf_counter() - started) * 1000,
                scores=[float(hit.get("score") or 0) for hit in hits],
                categories=[str(hit.get("type") or "unknown") for hit in hits],
                rerank_used=bool(getattr(getattr(service, "_cfg", None), "retrieval_global_result_rerank_enabled", False)),
                trace=result.trace.to_dict() if hasattr(result.trace, "to_dict") else None,
            )
        except Exception:
            logger.debug("retrieval monitoring record failed", exc_info=True)
    record_operation = getattr(service, "_billing_record", None)
    if callable(record_operation):
        with billing_scope(ctx, transport=transport, stage=stage):
            record_operation(
                meter_key=MeterKey.OP_MEMORY_SEARCH,
                stage=stage,
                ctx=ctx,
                input_units=1,
                unit_name="query",
                idempotency_key=f"search:{result.request_id}" if result.request_id else None,
                metadata={"top_k": top_k, "hits": len(hits)},
            )
    if observation:
        observation.search(result, "agfs" if use_agfs else "vector", search_top_k)
        if observation.save(candidate_response, public_hits=public_hits, budget=response_limit, emit_ids=emit_feedback_ids) is not None:
            return candidate_response
    return _attach_message_evidence(base_response, evidence, response_limit) if candidate_response is not base_response else candidate_response


def edit_file(
    service: Any,
    *,
    locator: str,
    old_string: str,
    new_string: str,
    replace_all: bool = False,
    session_id: str | None = None,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
) -> dict[str, Any]:
    """Delegate one exact source edit through the authenticated facade."""

    if not isinstance(replace_all, bool):
        raise ValueError("replace_all must be a boolean")
    root_slug, file_path = _parse_code_edit_locator(locator)
    _validate_request_size(
        service,
        {
            "locator": locator,
            "old_string": old_string,
            "new_string": new_string,
            "replace_all": replace_all,
            "session_id": session_id,
            "agent_id": agent_id,
        },
    )
    ctx = build_mcp_context(
        service,
        {"session_id": session_id, "agent_id": agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
    )
    return _public_result_mapping(
        service.edit_code_file(
            {
                "file_path": file_path,
                "old_string": old_string,
                "new_string": new_string,
                "replace_all": replace_all,
                "root_slug": root_slug,
                "_ctx": ctx,
            }
        ),
        operation="code file edit",
    )


def workspace_edit_path_is_safe(path: object) -> bool:
    """Return whether a path is acceptable to edit_workspace_file, without I/O."""

    return bool(_safe_code_path(path))


def workspace_edit_root_is_safe(root: object) -> bool:
    """Return whether an optional root slug is acceptable to edit_workspace_file."""

    return root is None or (
        isinstance(root, str) and _SAFE_ROOT_SLUG.fullmatch(root) is not None and root not in {".", ".."}
    )


def edit_workspace_file(
    service: Any,
    *,
    path: str,
    old_string: str,
    new_string: str,
    replace_all: bool = False,
    root: str | None = None,
    session_id: str | None = None,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
) -> str:
    """Edit a file by the workspace-relative path and root that search-edit hits display.

    Without ``root`` the edit resolves against the request's only registered
    workspace; with several workspaces the hit's root selects one.
    """

    if not isinstance(replace_all, bool):
        raise ValueError("replace_all must be a boolean")
    file_path = _safe_code_path(path)
    if not file_path:
        raise ValueError("path must be a workspace-relative file path")
    if not workspace_edit_root_is_safe(root):
        raise ValueError("root must be a workspace root slug")
    _validate_request_size(
        service,
        {
            "path": path,
            "root": root,
            "old_string": old_string,
            "new_string": new_string,
            "replace_all": replace_all,
            "session_id": session_id,
            "agent_id": agent_id,
        },
    )
    ctx = build_mcp_context(
        service,
        {"session_id": session_id, "agent_id": agent_id},
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
    )
    result = _public_result_mapping(
        service.edit_code_file(
            {
                "file_path": file_path,
                "old_string": old_string,
                "new_string": new_string,
                "replace_all": replace_all,
                "root_slug": root,
                "_ctx": ctx,
            }
        ),
        operation="code file edit",
    )
    edited = _safe_code_path(result.get("relative_path")) or file_path
    count = result.get("occurrences")
    count = count if type(count) is int and count > 0 else 1
    if result.get("edit_state") == "unchanged":
        return f"unchanged {edited}: new_string matches the current text"
    text = f"edited {edited}: {count} replacement{'s' if count != 1 else ''}"
    # The change is on disk either way; say when searches may still show old source.
    refresh = _SEARCH_EDIT_REFRESH_NOTES.get(str(result.get("refresh_state") or ""))
    return f"{text} ({refresh})" if refresh else text


def check_retrieval_quota(service: Any, ctx: Any, meter_key: str = MeterKey.OP_MEMORY_READ) -> None:
    check_quota = getattr(service, "_billing_check_quota", None)
    if callable(check_quota):
        check_quota(ctx, meter_key)


def record_retrieval_usage(service: Any, ctx: Any, payload: dict[str, Any], *, stage: str = "mcp.read_memory",
                           meter_key: str = MeterKey.OP_MEMORY_READ, unit_name: str = "item", **metadata: Any) -> dict[str, Any]:
    record_operation = getattr(service, "_billing_record", None)
    if callable(record_operation) and payload.get("ok") is not False:
        active_billing = current_billing_context()
        transport = active_billing.transport if active_billing else "mcp"
        with billing_scope(ctx, transport=transport, stage=stage):
            record_operation(meter_key=meter_key, stage=stage, ctx=ctx, input_units=1, unit_name=unit_name, metadata=metadata)
    return payload


def read_memory(
    service: Any,
    *,
    uri: str,
    unit_key: str | None = None,
    owner_agent_id: str | None = None,
    owner_scope: str | None = None,
    level: str = "all",
    max_chars: int = 12000,
    recover_original: bool = False,
    session_id: str | None = None,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
    run_id: str | None = None,
    attempt_id: str | None = None,
    include_feedback_ids: bool = False,
    source_retrieval_id: str | None = None,
    source_item_id: str | None = None,
    request_context: Any | None = None,
) -> dict[str, Any]:
    if level not in {"abstract", "overview", "content", "all"}:
        raise ValueError("level must be one of: abstract, overview, content, all")
    if max_chars < 1 or max_chars > 50000:
        raise ValueError("max_chars must be between 1 and 50000")
    if not isinstance(recover_original, bool):
        raise ValueError("recover_original must be a boolean")
    if unit_key is not None and (not isinstance(unit_key, str) or not unit_key.strip()):
        raise ValueError("unit_key must be a non-empty string")
    if owner_agent_id is not None:
        validate_identity_segment(owner_agent_id, "owner_agent_id")
    if owner_scope is not None and (owner_scope != "user" or owner_agent_id is not None):
        raise ValueError("owner_scope must be 'user' and cannot be combined with owner_agent_id")

    if recover_original:
        if owner_agent_id is not None or owner_scope is not None:
            raise ValueError("Case owner selectors are not supported with recover_original")
        if unit_key is not None:
            raise ValueError("unit_key is not supported with recover_original")
        if level != "all":
            raise ValueError("level is not supported with recover_original")
        if not isinstance(uri, str) or not uri.strip():
            raise ValueError("uri must be a filtered-output memory URI")
        if isinstance(max_chars, bool) or not isinstance(max_chars, int):
            raise ValueError("max_chars must be an integer with recover_original")
        _validate_request_size(
            service,
            {
                "uri": uri,
                "max_chars": max_chars,
                "recover_original": recover_original,
                "session_id": session_id,
                "agent_id": agent_id,
            },
        )
        max_chars = min(max_chars, _configured_max_response_chars(service))
        # Preserve a context supplied by the authenticated HTTP adapter.  When
        # the wrapper builds the context itself, use that same trusted context
        # for the recovery facade; do not reintroduce the optional raw
        # ``agent_id`` argument after transport/header resolution.  This keeps
        # the documented URI-only recovery call working for authenticated MCP
        # clients that bind the agent through the transport.
        ctx = request_context or build_mcp_context(
            service,
            {"session_id": session_id, "agent_id": agent_id},
            transport_headers=transport_headers,
            allow_stdio_env_auth=allow_stdio_env_auth,
            resolved_identity=resolved_identity,
            use_stdio_agent_default=True,
        )
        trusted_agent_id = getattr(ctx, "agent_id", "")
        active_billing = current_billing_context()
        try:
            with billing_scope(ctx, transport=active_billing.transport if active_billing else "mcp"):
                recovered = service.read_tool_output_original({
                    "memory_uri": uri,
                    "max_chars": max_chars,
                    "sessionId": session_id,
                    "agentId": trusted_agent_id,
                    "_ctx": ctx,
                })
            result = _public_result_mapping(recovered, operation="original-output recovery")
            return _bound_original_output_recovery_response(result, max_chars)
        except Exception as exc:
            raise_not_found_or_not_visible(exc)
            raise

    feedback_params = dict(run_id=run_id, attempt_id=attempt_id,
                           include_feedback_ids=include_feedback_ids,
                           source_retrieval_id=source_retrieval_id, source_item_id=source_item_id)
    _validate_request_size(
        service,
        {
            **{k: v for k, v in feedback_params.items() if v},
            "uri": uri,
            "level": level,
            "unit_key": unit_key,
            "owner_agent_id": owner_agent_id,
            "owner_scope": owner_scope,
            "max_chars": max_chars,
            "session_id": session_id,
            "agent_id": agent_id,
        },
    )
    response_limit = _configured_max_response_chars(service)
    text_budget = min(max_chars, response_limit)

    arguments = {"session_id": session_id, "agent_id": agent_id}
    ctx = request_context or build_mcp_context(
        service,
        arguments,
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
    )
    parsed = parse_ogmemory_uri(uri)
    if (owner_agent_id is not None or owner_scope is not None) and (parsed.kind != "item" or parsed.memory_type != "case"):
        raise ValueError("Case owner selectors require a case memory URI")

    if unit_key is not None and (parsed.kind != "item" or parsed.memory_type == "skill"):
        raise ValueError("unit_key requires a memory item URI")

    if parsed.kind in {"status", "types"}:
        return _truncate_payload(render_resource(service, uri, ctx), text_budget)
    check_retrieval_quota(service, ctx)

    if parsed.kind != "item":
        payload = render_resource(service, uri, ctx)
        return record_retrieval_usage(service, ctx, _truncate_payload(payload, text_budget))

    observation = (RecallObservation.start(service, ctx, "mcp_read", uri, feedback_params)
                   if unit_key is not None else None)
    try:
        if parsed.memory_type == "skill" and parsed.memory_id:
            source = parsed.skill_source or "generated"
            node = service.read_published_skill(ctx, parsed.memory_id, source=source)
            canonical_uri = internal_to_external_uri(node.uri, category=node.category)
            payload = {
                "uri": canonical_uri,
                "type": "skill",
                "id": parsed.memory_id,
                "untrusted_data_notice": UNTRUSTED_DATA_NOTICE,
            }
            if level in {"abstract", "all"}:
                payload["abstract"] = node.abstract
            if level in {"overview", "all"}:
                payload["overview"] = node.overview
            if level in {"content", "all"}:
                payload["content"] = node.content
            return record_retrieval_usage(service, ctx, _truncate_payload(payload, text_budget), type="skill")

        context_fs = service._get_context_fs()
        last_exc: Exception | None = None
        node = None
        if parsed.memory_type == "case":
            def read_fields(candidate, read_ctx):
                if hasattr(context_fs, "read_node_fields"):
                    return context_fs.read_node_fields(candidate, read_ctx, level)
                return context_fs.read_node(candidate, read_ctx)

            node = read_case_node(uri, ctx, context_fs, read_fields, owner_agent_id=owner_agent_id,
                                  owner_scope=owner_scope, unit_key=unit_key)
        else:
            node, last_exc = _read_memory_node(uri, ctx, context_fs, parsed.memory_type, level, unit_key)
        if node is None:
            if last_exc is not None:
                raise last_exc
            raise ValueError(f"URI does not reference a single memory: {uri}")
        canonical_uri = internal_to_external_uri(node.uri, category=node.category)
        canonical_parsed = parse_ogmemory_uri(canonical_uri)
        payload = {
            "uri": canonical_uri,
            "type": canonical_parsed.memory_type,
            "id": canonical_parsed.memory_id,
            "untrusted_data_notice": UNTRUSTED_DATA_NOTICE,
            **case_owner_fields(node.uri),
        }
        if unit_key is not None:
            payload.update(unit_key=unit_key, unit_revision=node.metadata["unit_revision"])
        if level in {"abstract", "all"}:
            payload["abstract"] = node.abstract
        if level in {"overview", "all"}:
            payload["overview"] = node.overview
        if level == "overview" and not node.overview and node.metadata.get("agent_memory_version") == 1:
            payload["content"] = node.content
            payload["level"] = "content"
        if level in {"content", "all"}:
            payload["content"] = node.content
        if unit_key is not None or node.metadata.get("grounding"):
            payload["grounding"] = node.metadata["grounding"]
        base_payload = _truncate_payload(payload, text_budget)
        candidate_payload, emit_feedback_ids, _ = _apply_feedback_id_budget(
            payload, base_payload, response_limit, observation,
            shrink=_shrink_read_for_feedback_ids,
        )
        record_retrieval_usage(service, ctx, base_payload,
                               type=canonical_parsed.memory_type, level=level)
        if observation and observation.save(candidate_payload, node=node, budget=text_budget, emit_ids=emit_feedback_ids) is not None:
            return candidate_payload
        return base_payload
    except Exception as exc:
        if observation:
            observation.failure(exc)
            observation.save(None)
        raise_not_found_or_not_visible(exc)
        raise


def delete_memory(
    service: Any,
    *,
    uri: str,
    reason: str | None = None,
    session_id: str | None = None,
    agent_id: str | None = None,
    client_request_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
    request_context: Any | None = None,
) -> dict[str, Any]:
    parsed = parse_ogmemory_uri(uri)
    if parsed.kind != "item":
        raise ValueError("delete_memory requires a single ogmemory://memories/{type}/{id} URI")
    if parsed.memory_type == "skill":
        raise ValueError("generated skills cannot be deleted through ogm_delete_memory")
    client_request_id = normalize_client_request_id(client_request_id, max_length=CLIENT_REQUEST_ID_MAX_LENGTH) or None
    _validate_request_size(
        service,
        {
            "uri": uri,
            "reason": reason,
            "session_id": session_id,
            "agent_id": agent_id,
            "client_request_id": client_request_id,
        },
    )

    arguments = {"session_id": session_id, "agent_id": agent_id}
    ctx = request_context or build_mcp_context(
        service,
        arguments,
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
    )

    try:
        last_exc: Exception | None = None
        result = None
        context_fs = getattr(service, "_get_context_fs", lambda: None)()
        for internal_uri in iter_internal_uri_candidates(uri, ctx, context_fs):
            try:
                result = service.forget_memory(
                    internal_uri,
                    ctx,
                    external_uri=uri,
                    reason=reason,
                    client_request_id=client_request_id,
                )
                break
            except Exception as exc:
                if not is_not_found_or_not_visible_error(exc):
                    raise
                last_exc = exc
        if result is None:
            if last_exc is not None:
                raise last_exc
            raise ValueError(f"URI does not reference a single memory: {uri}")
    except Exception as exc:
        raise_not_found_or_not_visible(exc)
        raise

    if result.get("ok", True) and result.get("deleted", True):
        idempotency_key = None
        if client_request_id:
            request_identity = (ctx.user_id, ctx.agent_id, ctx.session_id, internal_uri, client_request_id)
            idempotency_key = "delete:" + hashlib.sha256(json.dumps(request_identity).encode()).hexdigest()
        _mcp_billing_record(
            service,
            ctx,
            meter_key=MeterKey.OP_MEMORY_DELETE,
            stage="mcp.delete_memory",
            input_units=1,
            unit_name="item",
            idempotency_key=idempotency_key,
            metadata={"uri": uri, "type": parsed.memory_type},
        )
    return {
        "ok": bool(result.get("ok", True)),
        "deleted": bool(result.get("deleted", True)),
        "mode": result.get("mode", "archive"),
        "uri": uri,
        "type": parsed.memory_type,
        "id": parsed.memory_id,
        "client_request_id": client_request_id,
    }


def _read_memory_node(uri, ctx, context_fs, memory_type, level, unit_key):
    last_exc = None
    dreaming = getattr(context_fs, "dreaming_enabled", False) is True
    needs_full_node = dreaming or unit_key is not None or (
        level == "overview" and memory_type in {"tool_memory", "tool_evidence", "experience"})
    def read_fields(candidate, read_ctx):
        if hasattr(context_fs, "read_node_fields") and not needs_full_node:
            return context_fs.read_node_fields(candidate, read_ctx, level)
        return context_fs.read_node(candidate, read_ctx)

    for candidate in iter_internal_uri_candidates(uri, ctx, context_fs):
        try:
            return read_projected_node(context_fs, read_fields, candidate, ctx, unit_key=unit_key), None
        except Exception as exc:
            if not is_not_found_or_not_visible_error(exc):
                raise
            last_exc = exc
    return None, last_exc


def _hit_to_public(hit: RetrievedBlock) -> dict[str, Any]:
    external_uri = internal_to_external_uri(hit.uri, category=hit.category)
    parsed = parse_ogmemory_uri(external_uri)
    row = {
        "uri": external_uri,
        "type": parsed.memory_type or public_type_from_internal(hit.category, hit.uri),
        "id": external_id_from_uri(external_uri),
        "score": hit.score,
        "abstract": hit.abstract,
        "has_content": hit.has_content or bool(hit.content_excerpt),
        **case_owner_fields(hit.uri),
    }
    if hit.overview:
        row["overview"] = hit.overview
    if hit.content_excerpt:
        row["content_excerpt"] = hit.content_excerpt
    if unit_key := memory_unit_key(hit.metadata):
        row["unit_key"] = unit_key
        for field in ("unit_revision", "grounding"):
            if field in hit.metadata:
                row[field] = hit.metadata[field]
    for field in ("when", "who", "where"):
        value = (hit.metadata or {}).get(field)
        if value:
            row[field] = value
    return row


def _internal_search_top_k(service: Any, query: str, requested_top_k: int) -> int:
    if not is_temporal_query(query):
        return requested_top_k
    max_top_k = getattr(getattr(service.get_read_api(), "_cfg", None), "max_top_k", 50)
    return min(max_top_k, 50, max(requested_top_k * 3, 15))


def _bounded_grounding(sources: list, max_chars: int) -> tuple[list, int]:
    selected, used = [], 0
    for source in sources:
        cost = len(json.dumps(source, ensure_ascii=False))
        if used + cost > max_chars:
            break
        selected.append(source)
        used += cost
    return selected, used


def _mcp_response_chars(payload: Mapping[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, default=str))


def _attach_message_evidence(
    response: dict[str, Any], evidence: Any, response_limit: int, reserved_overhead: int = 0,
) -> dict[str, Any]:
    if not evidence:
        return response
    from retrieval.evidence.context import evidence_is_incomplete, fit_evidence_payload

    if evidence["evidence"] or evidence_is_incomplete(evidence["diagnostics"]):
        fitted = fit_evidence_payload(evidence, response_limit - _mcp_response_chars(response) - reserved_overhead)
        if fitted is not None:
            response["message_evidence"] = fitted
        if fitted is None or len(fitted["evidence"]) < len(evidence["evidence"]):
            response["truncated"] = True
    return response


def _shrink_search_for_feedback_ids(
    payload: dict[str, Any],
    response: dict[str, Any],
    response_limit: int,
    total_chars_for: Callable[[Mapping[str, Any]], int],
) -> tuple[dict[str, Any] | None, set[int]]:
    kept: list[dict[str, Any]] = []
    candidate = {**response, "hits": kept, "truncated": True}
    clipped: set[int] = set()
    for orig_hit in payload["hits"]:
        kept.append(orig_hit)
        if (excess := total_chars_for(candidate) - response_limit) <= 0:
            continue
        hit_text = _payload_text_chars(orig_hit)
        if hit_text > excess:
            kept[-1] = _truncate_query_payload({"hits": [orig_hit]}, hit_text - excess)["hits"][0]
            if total_chars_for(candidate) <= response_limit:
                clipped.add(len(kept) - 1)
                break
        kept.pop()
        break
    return (candidate, clipped) if (kept or not response["hits"]) else (None, set())


def _shrink_read_for_feedback_ids(
    payload: dict[str, Any],
    response: dict[str, Any],
    response_limit: int,
    total_chars_for: Callable[[Mapping[str, Any]], int],
) -> tuple[dict[str, Any] | None, set[int] | None]:
    used = _payload_text_chars(response)
    overflow = total_chars_for(response) - response_limit
    return (_truncate_payload(payload, used - overflow), None) if used > overflow else (None, None)


def _apply_feedback_id_budget(
    payload: dict[str, Any],
    response: dict[str, Any],
    response_limit: int,
    observation: RecallObservation | None,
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
        return _mcp_response_chars(observation.with_placeholder_feedback_ids(resp))

    base_len = _mcp_response_chars(response)
    initial_total = _total(response)
    if initial_total <= response_limit:
        return response, True, initial_total - base_len
    candidate, new_clipped = shrink(payload, response, response_limit, _total)
    if candidate is not None and (cand_total := _total(candidate)) <= response_limit:
        if new_clipped is not None:
            observation.clipped_hits.clear()
            observation.clipped_hits.update(new_clipped)
        return candidate, True, cand_total - _mcp_response_chars(candidate)
    return response, False, 0


def _payload_text_chars(payload: Mapping[str, Any]) -> int:
    total = sum(
        len(payload[k])
        for k in ("abstract", "overview", "content", "content_excerpt")
        if isinstance(payload.get(k), str)
    )
    if isinstance(payload.get("grounding"), list):
        total += sum(len(json.dumps(item, ensure_ascii=False, default=str)) for item in payload["grounding"])
    return total


def _truncate_payload(payload: dict[str, Any], max_chars: int) -> dict[str, Any]:
    remaining = max_chars
    truncated = bool(payload.get("truncated", False))
    result: dict[str, Any] = {}
    for key, value in payload.items():
        if isinstance(value, str) and key in {"abstract", "overview", "content"}:
            if len(value) > remaining:
                result[key] = value[: max(0, remaining)]
                truncated = True
                remaining = 0
            else:
                result[key] = value
                remaining -= len(value)
        elif key == "grounding" and isinstance(value, list):
            result[key], used = _bounded_grounding(value, remaining)
            remaining -= used
            truncated = truncated or len(result[key]) < len(value)
        else:
            result[key] = value
    result["truncated"] = truncated
    return result


def _truncate_query_payload(payload: dict[str, Any], max_chars: int, *, clipped: set[int] | None = None) -> dict[str, Any]:
    remaining = max_chars
    truncated = False
    result = dict(payload)
    truncated_hits: list[dict[str, Any]] = []
    for hit in payload.get("hits", []):
        if remaining <= 0:
            truncated = True
            break
        row = dict(hit)
        cut = False
        for field in ("abstract", "overview", "content_excerpt"):
            value = row.get(field)
            if not isinstance(value, str):
                continue
            if len(value) > remaining:
                row[field] = value[: max(0, remaining)]
                cut = True
                remaining = 0
            else:
                remaining -= len(value)
        if isinstance(row.get("grounding"), list):
            sources = row["grounding"]
            row["grounding"], used = _bounded_grounding(sources, remaining)
            remaining -= used
            cut = cut or len(row["grounding"]) < len(sources)
        if cut:
            truncated = True
            if clipped is not None:
                clipped.add(len(truncated_hits))
        truncated_hits.append(row)
    result["hits"] = truncated_hits
    result["truncated"] = truncated
    return result


def _truncate_memory_list_payload(
    payload: dict[str, Any], max_chars: int, entries: list[tuple[str, dict[str, Any]]]
) -> dict[str, Any]:
    result = dict(payload)
    result.setdefault("truncated", False)
    if len(json.dumps(result, ensure_ascii=False, default=str)) <= max_chars:
        return result

    memories = list(payload.get("memories", []))
    result["memories"] = []
    result["count"] = 0
    result["truncated"] = True
    result.pop("next_cursor", None)
    if len(json.dumps(result, ensure_ascii=False, default=str)) > max_chars:
        raise ValueError(
            "mcp_max_response_chars is too small for ogm_list_memories metadata"
        )
    for memory, entry in zip(memories, entries):
        candidate = dict(result)
        candidate["memories"] = [*result["memories"], memory]
        candidate["count"] = len(candidate["memories"])
        candidate["next_cursor"] = _memory_list_cursor(entry)
        if len(json.dumps(candidate, ensure_ascii=False, default=str)) > max_chars:
            break
        result = candidate
    if not result["memories"]:
        raise ValueError(
            "mcp_max_response_chars is too small for one ogm_list_memories item"
        )
    return result


def _configured_max_request_bytes(service: Any) -> int:
    value = int(getattr(service._cfg, "mcp_max_request_bytes", 1048576) or 1048576)
    return max(1, value)


def _configured_max_response_chars(service: Any) -> int:
    value = int(getattr(service._cfg, "mcp_max_response_chars", 50000) or 50000)
    return max(1, min(value, 50000))


def _canonical_code_query(query: str) -> str:
    """Normalize supported symbol-query forms for canonical code search."""

    normalized = str(query or "").strip()
    for pattern, template in _CODE_QUERY_NORMALIZERS:
        match = pattern.fullmatch(normalized)
        if match is not None:
            return template.format(symbol=match.group(1))
    return normalized


def _safe_code_path(value: object) -> str:
    raw = str(value or "").strip()
    if (
        not raw
        or raw.startswith("/")
        or "\\" in raw
        or "\x00" in raw
        or _URI_OR_DRIVE_PREFIX.match(raw)
        or any(part in {"", ".", ".."} for part in raw.split("/"))
    ):
        return ""
    try:
        return str(normalize_posix_relative_path(raw))
    except ResourceIdentityError:
        return ""


def _parse_code_edit_locator(locator: object) -> tuple[str, str]:
    """Decode one rendered, root-qualified code locator for the edit facade."""

    raw = str(locator or "").strip()
    match = _CODE_LOCATOR_WITH_LINES.fullmatch(raw)
    if match is not None:
        raw = match.group("path")
    else:
        rendered_match = _CODE_RENDERED_LOCATOR_WITH_LINES.fullmatch(raw)
        if rendered_match is not None:
            raw = rendered_match.group("path")
        else:
            qualifier_indexes = [
                index
                for marker in (" symbol=", " signature=")
                if (index := raw.find(marker)) >= 0
            ]
            if qualifier_indexes:
                qualifier_index = min(qualifier_indexes)
                qualifiers = raw[qualifier_index + 1 :]
                if _CODE_RENDERED_LOCATOR_QUALIFIERS.fullmatch(qualifiers) is None:
                    raise ValueError("locator must be a safe root-qualified code locator")
                raw = raw[:qualifier_index]
    safe = _safe_code_path(raw)
    if not safe or "/" not in safe:
        raise ValueError("locator must be a safe root-qualified code locator")
    root_slug, file_path = safe.split("/", 1)
    if (
        _SAFE_ROOT_SLUG.fullmatch(root_slug) is None
        or root_slug in {".", ".."}
        or not _safe_code_path(file_path)
    ):
        raise ValueError("locator must be a safe root-qualified code locator")
    return root_slug, file_path


def _safe_code_hit_locator(hit: Mapping[str, Any]) -> tuple[str, int | None, int | None]:
    relative_path = _safe_code_path(hit.get("relative_path"))
    root_slug = str(hit.get("root_slug") or "").strip()
    if root_slug and (
        _SAFE_ROOT_SLUG.fullmatch(root_slug) is None or root_slug in {".", ".."}
    ):
        root_slug = ""
    path = f"{root_slug}/{relative_path}" if root_slug and relative_path else relative_path

    start_line = hit.get("start_line")
    end_line = hit.get("end_line")
    if (
        isinstance(start_line, bool)
        or not isinstance(start_line, int)
        or isinstance(end_line, bool)
        or not isinstance(end_line, int)
        or start_line < 1
        or end_line < start_line
    ):
        start_line = None
        end_line = None

    if not path:
        locator = str(hit.get("locator") or "").strip()
        locator_match = _CODE_LOCATOR_WITH_LINES.fullmatch(locator)
        if locator_match is not None:
            path = _safe_code_path(locator_match.group("path"))
            locator_start = int(locator_match.group("start"))
            locator_end = int(locator_match.group("end"))
            if locator_end >= locator_start:
                start_line = locator_start
                end_line = locator_end
        else:
            path = _safe_code_path(locator)
    return path, start_line, end_line


def _safe_inline_code_metadata(value: object, *, max_chars: int) -> str:
    rendered = " ".join(str(value or "").split())
    return rendered[:max_chars]


def _code_search_hit_blocks(result: Mapping[str, Any]) -> list[tuple[str, str, dict, str]]:
    raw_hits = result.get("evidence")
    if not isinstance(raw_hits, list):
        raw_hits = result.get("results")
    if not isinstance(raw_hits, list):
        return []

    blocks: list[tuple[str, str, dict, str]] = []
    seen: set[tuple[str, int | None, int | None, str, str, str]] = set()
    related_seen: set[str] = set()
    for raw_hit in raw_hits:
        if not isinstance(raw_hit, Mapping):
            continue
        path, start_line, end_line = _safe_code_hit_locator(raw_hit)
        if not path:
            continue
        excerpt = str(raw_hit.get("excerpt") or raw_hit.get("content") or "").rstrip()
        if not excerpt.strip():
            continue
        symbol = _safe_inline_code_metadata(raw_hit.get("symbol"), max_chars=200)
        signature = _safe_inline_code_metadata(raw_hit.get("signature"), max_chars=500)
        dedupe_key = (path, start_line, end_line, symbol, signature, excerpt)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)

        # Keep the copyable edit locator separate from display metadata.
        locator = "edit_target: " + json.dumps({"locator": path}, ensure_ascii=False)
        qualifiers = []
        if start_line is not None and end_line is not None:
            qualifiers.append(f"lines {start_line}-{end_line}")
        if symbol:
            qualifiers.append(f"symbol={symbol}")
        repeated_signature = ""
        if signature and signature != symbol:
            if qualifiers and signature in excerpt.partition("\n")[0]:
                repeated_signature = f" signature={signature}\n"
            qualifiers.append(f"signature={signature}")
        if qualifiers:
            locator = f"{locator}\n# {' '.join(qualifiers)}"
        related = []
        edges = raw_hit.get("graph_context")
        for edge in edges if isinstance(edges, (list, tuple)) else ():
            if len(related_seen) >= 3:
                break
            if not isinstance(edge, Mapping) or not isinstance(edge.get("target_locator"), str):
                continue
            if any(ord(c) < 32 or ord(c) == 127 for c in edge["target_locator"]):
                continue
            try:
                root, file_path = _parse_code_edit_locator(edge["target_locator"])
            except ValueError:
                continue
            target = f"{root}/{file_path}"
            if target != path and target not in related_seen and len(target) <= 200:
                related_seen.add(target)
                related.append(target)
        if related:
            locator += "\n# related_files: " + json.dumps(related, ensure_ascii=False)
        coverage = raw_hit.get("coverage")
        safe_coverage = {}
        if isinstance(coverage, Mapping):
            for key in ("truncated", "implementation_complete"):
                if type(coverage.get(key)) is bool:
                    safe_coverage[key] = coverage[key]
            def valid_range(value):
                return (isinstance(value, (list, tuple)) and len(value) == 2
                        and all(type(n) is int for n in value) and 0 < value[0] <= value[1])
            if valid_range(coverage.get("source_lines")):
                safe_coverage["source_lines"] = coverage["source_lines"]
            ranges = coverage.get("read_lines")
            if isinstance(ranges, (list, tuple)) and len(ranges) <= 2 and all(valid_range(v) for v in ranges):
                safe_coverage["read_lines"] = ranges
        blocks.append((locator, excerpt, safe_coverage, repeated_signature))
    return blocks


def _clip_code_excerpt(excerpt: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(excerpt) <= max_chars:
        return excerpt
    if max_chars <= len(_CODE_EXCERPT_CLIPPED_MARKER):
        return excerpt[:max_chars]
    return (
        excerpt[: max_chars - len(_CODE_EXCERPT_CLIPPED_MARKER)].rstrip()
        + _CODE_EXCERPT_CLIPPED_MARKER
    )


def _code_search_retry_hint(result: Mapping[str, Any]) -> str:
    """Explain bounded empty searches using counts, never private source paths."""
    diagnostics = result.get("diagnostics")
    if not isinstance(diagnostics, Mapping):
        return ""
    corpus = diagnostics.get("corpus") or {}
    discovery = diagnostics.get("discovery") or {}
    if not isinstance(corpus, Mapping) or not isinstance(discovery, Mapping):
        return ""
    hint = ""
    if discovery.get("scope_path_count", 0) and corpus.get("files_scope_checked") == 0:
        hint += (
            "# no_files_in_scope: No source files were inspected under the requested scope. "
            "scope.paths uses workspace-relative paths without the root slug shown in edit locators: "
            "for locator ROOT/src/module.py use paths=['src/module.py']. "
            "Check the path, or omit paths to search the registered workspace.\n"
        )
    if corpus.get("grep_term_count", 0) and corpus.get("files_scope_checked", 0) and not corpus.get("files_grep_matched"):
        hint = (
            "# no_same_file_grep_match: Within the files inspected, no file's source content contains all scope.grep_terms. "
            "These are case-insensitive literal AND filters within one file, not alternative terms, regexes or semantic concepts. "
            "Paths, metadata and generated summaries do not satisfy these filters. "
            "Retry with one known literal, omit grep_terms, or search independent targets separately.\n"
        )
    if any(discovery.get(k) for k in ("pool_limit_reached", "file_limit_reached", "entry_limit_reached", "deadline_reached", "read_limit_reached")):
        hint += (
            "# bounded_search: Only a bounded candidate subset was inspected; zero hits do not prove "
            "absence from the workspace. Retry with a more specific workspace-relative file or directory in scope.paths.\n"
        )
    return hint


def _seen_hit_key(locator: str, excerpt: str) -> tuple[str, str]:
    """Identify a rendered hit by its locator header and exact excerpt text."""

    digest = hashlib.sha256(excerpt.encode("utf-8", "surrogatepass")).hexdigest()
    return locator.partition("\n# related_files:")[0], digest


def _seen_hits_for_session(account_id: object, transport_headers: Mapping[str, Any] | None) -> set | None:
    """Return the bounded seen-hit set for one MCP HTTP session, if identifiable."""

    session_id = next(
        (str(v) for k, v in (transport_headers or {}).items() if str(k).lower() == "mcp-session-id"),
        "",
    ).strip()
    if not session_id or len(session_id) > 256:
        return None
    key = (str(account_id or ""), session_id)
    with _SEEN_HITS_LOCK:
        seen = _SEEN_HITS.pop(key, None)
        if seen is None or len(seen) >= _SEEN_HITS_MAX_PER_SESSION:
            seen = set()
        _SEEN_HITS[key] = seen
        while len(_SEEN_HITS) > _SEEN_HITS_MAX_SESSIONS:
            _SEEN_HITS.popitem(last=False)
        return seen


def _workspace_relative_code_path(locator: str) -> str:
    """Strip the root slug so the path matches native file tools and scope.paths."""

    try:
        return _parse_code_edit_locator(locator)[1]
    except ValueError:
        return locator


def _compact_code_hit_prefix(index: int, locator: str, note: str, repeated_signature: str) -> str:
    """Render one hit header line from the internal multi-line locator form."""

    first, _, rest = locator.partition("\n")
    try:
        path = json.loads(first.removeprefix("edit_target: "))["locator"]
    except (ValueError, TypeError, KeyError):
        path = first
    try:
        root, relative = _parse_code_edit_locator(str(path))
        parts = [f"# hit {index}: {relative}", f"root={root}"]
    except ValueError:
        parts = [f"# hit {index}: {path}"]
    drop = repeated_signature.strip()
    for line in rest.splitlines():
        if line.startswith("# related_files: "):
            try:
                related = json.loads(line.removeprefix("# related_files: "))
            except ValueError:
                continue
            parts.append("related=" + ",".join(_workspace_relative_code_path(str(p)) for p in related))
            continue
        line = line.removeprefix("#").strip()
        if drop:
            line = line.replace(drop, "", 1).strip()
        if line:
            parts.append(line)
    note = note.strip().removeprefix("# coverage: ")
    if note == "complete":
        parts.append("complete")
    elif note:
        parts.append("coverage=" + note)
    return "\n" + " ".join(parts) + "\n"


def _render_code_search_result(
    result: Mapping[str, Any],
    *,
    query: str,
    max_chars: int,
    compact: bool = False,
    include_seen: bool = False,
    seen_hits: set[tuple[str, str]] | None = None,
) -> str:
    """Project one bounded, deduplicated Agent-facing code-search result.

    ``compact`` renders each hit header on one line with a workspace-relative
    path.  It is meant for search-edit surfaces, where no edit facade consumes
    root-qualified ``edit_target`` locators and every repeated header line is
    re-read by the Agent on all later turns.  ``seen_hits`` is the caller's
    per-session record; hits already rendered with identical text collapse to
    a one-line "shown earlier" header.
    """

    status = str(result.get("status") or "error").strip().lower()
    if status not in _CODE_SEARCH_STATUSES:
        status = "error"
    safe_query = " ".join(str(query or "").split())
    blocks = _code_search_hit_blocks(result)
    retry_hint = _code_search_retry_hint(result) if not blocks else ""

    def header_for(count):
        query_line = "" if blocks else f"# query: {safe_query}\n"
        return (
            f"# code_search status: {status}\n"
            f"{query_line}"
            f"# hit_count: {count}\n"
            f"# {CODE_EVIDENCE_UNTRUSTED_NOTICE}\n"
            f"{retry_hint}"
        )

    # Reserve the largest hit-count width before fitting blocks.
    reserved_header = header_for(len(blocks))
    if len(reserved_header) >= max_chars:
        return reserved_header[:max_chars]

    selected: list[str] = []
    used = len(reserved_header)
    for index, (locator, excerpt, coverage, repeated_signature) in enumerate(blocks, start=1):
        # The key includes the excerpt itself, so a file changed since the
        # earlier result (by any tool) is shown in full again.
        seen_key = _seen_hit_key(locator, excerpt) if compact and seen_hits is not None else None

        def prefix_for(locator, coverage):
            note = "# coverage: " + json.dumps(coverage, separators=(",", ":")) + "\n" if coverage else ""
            if (coverage.get("truncated") is False and coverage.get("read_lines") == []
                    and coverage.get("implementation_complete") is not False):
                span = re.search(r"(?m)^# lines (\d+)-(\d+)(?: |$)", locator)
                if span and [int(n) for n in span.groups()] == coverage.get("source_lines"):
                    note = "# coverage: complete\n"
            if compact:
                return _compact_code_hit_prefix(index, locator, note, repeated_signature)
            return f"\n# hit {index}\n{locator}\n{note}"
        remaining = max_chars - used
        if not include_seen and seen_key is not None and seen_key in seen_hits:
            # Identical lines are already in this session's context; repeating
            # them would be re-read on every later turn.
            prefix = _compact_code_hit_prefix(index, locator, "", repeated_signature).rstrip("\n")
            prefix += " (unchanged, shown earlier)"
            if remaining <= len(prefix):
                break
            selected.append(prefix)
            used += len(prefix)
            continue
        prefix = prefix_for(locator, coverage)
        if "\n# related_files:" in locator and len(prefix) + len(excerpt) > remaining:
            locator = locator.split("\n# related_files:", 1)[0]
            prefix = prefix_for(locator, coverage)
        clipped = len(prefix) + len(excerpt) > remaining
        if clipped:
            # Transport truncation invalidates completeness and displayed line spans.
            span = re.search(r"(?m)^# lines (\d+)-(\d+)", locator)
            source_lines = coverage.get("source_lines") or ([int(n) for n in span.groups()] if span else None)
            coverage = {"truncated": True}
            if source_lines:
                coverage["read_lines"] = [source_lines]
            locator = re.sub(r"(?m)^# lines \d+-\d+ ?", "# ", locator)
            prefix = prefix_for(locator, coverage)
        if remaining <= len(prefix):
            break
        clipped_excerpt = _clip_code_excerpt(excerpt, remaining - len(prefix))
        if not clipped_excerpt:
            break
        if repeated_signature and not clipped and not compact:
            prefix = prefix.replace(repeated_signature, "\n", 1)
        block = prefix + clipped_excerpt
        selected.append(block)
        used += len(block)
        if clipped:
            break
        if seen_key is not None:
            seen_hits.add(seen_key)

    rendered = header_for(len(selected)) + "".join(selected)
    return rendered[:max_chars]


def _public_result_mapping(value: object, *, operation: str) -> dict[str, Any]:
    """Require the facade result schema before returning it to an MCP caller."""

    if not isinstance(value, Mapping):
        raise RuntimeError(f"{operation} returned an invalid result")
    result: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise RuntimeError(f"{operation} returned an invalid result")
        result[key] = item
    return result


def _code_search_budget_for_response(
    service: Any,
    budget: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Apply the MCP response cap through the canonical code-search budget."""

    response_cap = _configured_max_response_chars(service)
    effective = dict(budget or {})
    deadline = getattr(service._cfg, "mcp_candidate_search_default_deadline_ms", None)
    if deadline is not None and getattr(service._cfg, "code_retrieval_mode", None) == "candidate_local":
        effective.setdefault("route_deadline_ms", deadline)
    requested_batch = effective.get("batch_chars")
    if requested_batch is None:
        effective_batch = response_cap
    elif isinstance(requested_batch, int) and not isinstance(requested_batch, bool):
        effective_batch = min(requested_batch, response_cap)
    else:
        # Leave malformed values for the canonical DTO validator rather than
        # normalizing an adapter-only interpretation of them.
        effective_batch = requested_batch
    effective["batch_chars"] = effective_batch

    requested_snippet = effective.get("snippet_chars")
    if requested_snippet is None:
        effective_snippet = response_cap
        if isinstance(effective_batch, int) and not isinstance(effective_batch, bool):
            effective_snippet = min(effective_snippet, effective_batch)
    elif isinstance(requested_snippet, int) and not isinstance(requested_snippet, bool):
        effective_snippet = min(requested_snippet, response_cap)
    else:
        # The active-search request owns validation of invalid caller values.
        effective_snippet = requested_snippet
    effective["snippet_chars"] = effective_snippet
    return effective


def _validate_request_size(service: Any, payload: dict[str, Any]) -> None:
    max_bytes = _configured_max_request_bytes(service)
    encoded = json.dumps(payload, ensure_ascii=False, default=str, sort_keys=True).encode("utf-8")
    if len(encoded) > max_bytes:
        raise ValueError(f"MCP request exceeds mcp_max_request_bytes ({max_bytes})")


def _prepare_write_memory(
    service: Any, *, text: str | None = None, messages: list[dict[str, Any]] | None = None,
    session_id: str | None = None, agent_id: str | None = None, client_request_id: str | None = None,
    trace_request_id: Any = None, force_extract: bool = False, wait: bool = False,
    transport_headers: dict[str, Any] | None = None, allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None, request_context: Any | None = None,
):
    if session_id is None or not session_id.strip():
        raise ValueError("session_id is required for write_memory")
    client_request_id = normalize_client_request_id(client_request_id, max_length=CLIENT_REQUEST_ID_MAX_LENGTH) or None
    retry_target = (
        parse_trace_retry_request(trace_request_id, client_request_id=client_request_id)
        if trace_request_id is not None else None
    )
    normalized_messages = _normalize_write_messages(text=text, messages=messages)
    reserved_trace_id = retry_target.token if retry_target is not None else max_trace_retry_id(client_request_id)
    for candidate_messages in (messages or normalized_messages, normalized_messages):
        _validate_request_size(service, {
            "messages": candidate_messages, "session_id": session_id, "agent_id": agent_id,
            "client_request_id": client_request_id, "trace_request_id": reserved_trace_id,
            "force_extract": force_extract, "wait": wait,
        })
    ctx = request_context or build_mcp_context(
        service, {"session_id": session_id, "agent_id": agent_id},
        transport_headers=transport_headers, allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
    )
    base_response = {
        "session_id": session_id, "agent_id": agent_id or ctx.agent_id,
        "client_request_id": client_request_id, "submitted_messages": len(normalized_messages),
    }
    return ctx, client_request_id, retry_target, normalized_messages, base_response


def _run_write_trace_retry(
    service: Any, ctx: Any, trace_messages: list[dict[str, Any]], *,
    session_id: str, agent_id: str | None, retry_target: TraceRetryTarget, base_response: dict[str, Any],
) -> tuple[dict[str, Any], TraceCaptureResult]:
    outcome = capture_write_trace_result(service, ctx, trace_messages, session_id=session_id, target=retry_target)
    _record_mcp_write_audit(
        service, ctx, session_id=session_id, agent_id=agent_id, client_request_id=retry_target.request_id,
        result="success" if outcome.captured else "failed",
        details={"status": "trace_retry", "trace_captured": outcome.captured, "error_code": outcome.error_code},
    )
    return {**trace_retry_outcome_fields(outcome), **base_response, "accepted_messages": 0, "stats": {}}, outcome


def retry_write_memory_trace(service: Any, *, trace_request_id: Any, **kwargs: Any) -> tuple[dict[str, Any], TraceCaptureResult]:
    """Validate and execute a trace-only retry for write_memory, returning payload and raw TraceCaptureResult."""
    if trace_request_id is None:
        raise ValueError("Invalid trace_request_id")
    ctx, _, retry_target, normalized_messages, base_response = _prepare_write_memory(
        service, trace_request_id=trace_request_id, **kwargs,
    )
    if retry_target is None:
        raise ValueError("Invalid trace_request_id")
    return _run_write_trace_retry(
        service, ctx, kwargs.get("messages") or normalized_messages,
        session_id=kwargs["session_id"], agent_id=kwargs.get("agent_id"),
        retry_target=retry_target, base_response=base_response,
    )


def write_memory(
    service: Any,
    *,
    text: str | None = None,
    messages: list[dict[str, Any]] | None = None,
    session_id: str | None = None,
    agent_id: str | None = None,
    client_request_id: str | None = None,
    trace_request_id: str | None = None,
    force_extract: bool = False,
    wait: bool = False,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
    request_context: Any | None = None,
) -> dict[str, Any]:
    write_kwargs: dict[str, Any] = dict(
        text=text, messages=messages, session_id=session_id, agent_id=agent_id,
        client_request_id=client_request_id, force_extract=force_extract, wait=wait,
        transport_headers=transport_headers, allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity, request_context=request_context,
    )
    if trace_request_id is not None:
        return retry_write_memory_trace(service, trace_request_id=trace_request_id, **write_kwargs)[0]
    ctx, client_request_id, _, normalized_messages, base_response = _prepare_write_memory(service, **write_kwargs)
    params: dict[str, Any] = {
        "sessionId": session_id,
        "messages": normalized_messages,
        "_ctx": ctx,
    }
    if agent_id:
        params["agentId"] = agent_id
    if client_request_id:
        params["clientRequestId"] = client_request_id
        params["client_request_id"] = client_request_id
        params["retryInBackground"] = True
    if force_extract:
        params["forceExtract"] = True
    params["wait"] = bool(wait)

    try:
        with billing_scope(
            ctx,
            transport=_billing_transport(),
            stage="mcp.write_memory",
            client_request_id=client_request_id or "",
        ):
            result = service.after_turn(params)
    except QuotaExceededError:
        raise
    except Exception as exc:
        from core.write_contract import error_fields, normalize_write_result
        fields = error_fields(exc, client_request_id)
        if fields["error_detail"]["code"] == "WRITE_INTERNAL_ERROR":
            _record_mcp_write_audit(
                service, ctx, session_id=session_id, agent_id=agent_id,
                client_request_id=client_request_id, result="failed",
                details={"error": f"{type(exc).__name__}: {exc}"},
            )
            raise
        result = normalize_write_result({"ok": False, "accepted": False,
                                         "status": "failed", **fields}, client_request_id)

    from core.write_contract import PUBLIC_FIELDS, public_write_result
    raw_status = result.get("status")
    accepted = bool(result.get("accepted")) if "accepted" in result else not (
        result.get("ok") is False
        or result.get("retryable") is True
        or (isinstance(raw_status, int) and 400 <= raw_status <= 599)
        or raw_status in {"failed", "error", "rejected"}
    )
    _record_mcp_write_audit(
        service,
        ctx,
        session_id=session_id,
        agent_id=agent_id,
        client_request_id=client_request_id,
        result="success" if accepted else "failed",
        details={
            "status": result.get("status", "accepted"),
            "accepted_messages": len(normalized_messages) if accepted else 0,
            "force_extract_requested": force_extract,
            "wait_requested": wait,
        },
    )

    accepted_messages = len(normalized_messages) if accepted else 0
    trace_fields: dict[str, Any] = {}
    if accepted:
        trace_id = client_request_id or str(result.get("request_id") or "").strip() or None
        outcome = capture_write_trace_result(
            service, ctx, messages or normalized_messages,
            session_id=session_id, client_request_id=trace_id,
        )
        trace_fields = trace_capture_fields(outcome)
    result = public_write_result(result)
    return {
        "ok": result.get("ok", accepted),
        "status": result.get("status", "accepted"),
        "retryable": bool(result.get("retryable", False)),
        **base_response,
        "accepted_messages": accepted_messages,
        "stats": _public_write_stats(result),
        **{key: result[key] for key in PUBLIC_FIELDS if key in result},
        **trace_fields,
    }


def get_write_request_status(service, *, session_id, client_request_id, agent_id=None,
                             transport_headers=None, allow_stdio_env_auth=True,
                             resolved_identity=None, request_context=None):
    ctx = request_context or build_mcp_context(
        service, {"session_id": session_id, "agent_id": agent_id},
        transport_headers=transport_headers, allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity)
    from core.write_contract import public_write_result

    return public_write_result(service.get_write_request_status({
        "sessionId": session_id, "clientRequestId": client_request_id, "_ctx": ctx,
    }))


def validate_write_arguments(arguments: Mapping[str, Any]) -> None:
    unknown = sorted(set(arguments) - _WRITE_ARGUMENT_FIELDS)
    if unknown:
        raise ValueError(f"write_memory cannot set unsupported fields: {', '.join(unknown)}")


def _normalize_write_messages(
    *,
    text: str | None,
    messages: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if text is not None and messages is not None:
        raise ValueError("Provide either text or messages, not both")
    if text is not None:
        if not text.strip():
            raise ValueError("text must not be empty")
        return [{"role": "user", "content": text}]
    if not messages:
        raise ValueError("messages or text is required")

    normalized: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise ValueError(f"messages[{index}] must be an object")
        forbidden = sorted(k for k in message if k in _FORBIDDEN_WRITE_FIELDS)
        if forbidden:
            raise ValueError(
                f"messages[{index}] cannot set atomic memory fields: {', '.join(forbidden)}"
            )
        role = str(message.get("role") or "").strip()
        content = message.get("content")
        if role not in {"system", "user", "assistant", "tool"}:
            raise ValueError(f"messages[{index}].role must be system, user, assistant, or tool")
        if isinstance(content, list):
            content = json.dumps(content, ensure_ascii=False)
        if not content and role == "assistant":
            content = message.get("reasoning_content") or message.get("reasoning")
            if not content and message.get("tool_calls"):
                content = json.dumps(message["tool_calls"], ensure_ascii=False)
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"messages[{index}].content must be a non-empty string")
        normalized_message: dict[str, Any] = {"role": role, "content": content}
        if message.get("id"):
            normalized_message["id"] = str(message["id"])
        if message.get("created_at"):
            normalized_message["created_at"] = str(message["created_at"])
        normalized.append(normalized_message)
    return normalized


def _record_mcp_write_audit(
    service: Any,
    ctx: Any,
    *,
    session_id: str,
    agent_id: str | None,
    client_request_id: str | None,
    result: str,
    details: dict[str, Any],
) -> None:
    get_audit_service = getattr(service, "get_audit_service", None)
    if not callable(get_audit_service):
        return
    try:
        get_audit_service().record(
            ctx.account_id,
            actor=ctx.user_id,
            target=session_id,
            action="mcp.write_memory",
            result=result,
            trace_id=ctx.trace_id,
            details={
                "role": str(ctx.role),
                "agent_id": agent_id or ctx.agent_id,
                "session_id": session_id,
                "client_request_id": client_request_id,
                **details,
            },
        )
    except Exception:
        return


def _public_write_stats(result: dict[str, Any]) -> dict[str, Any]:
    allowed_fields = {
        "pending_tokens",
        "buffered_tokens",
        "candidates_extracted",
        "writes_completed",
        "writes_failed",
        "task_id",
        "reason",
    }
    stats: dict[str, Any] = {}
    for field in allowed_fields:
        value = result.get(field)
        if isinstance(value, (str, int, float, bool)) or value is None:
            stats[field] = value
    return stats


def search_shared_memory(
    service,
    *,
    query: str,
    space_ids: list[str],
    kind: str | None = None,
    top_k: int = 10,
    max_context_tokens: int = 4096,
    mode: str = "hybrid",
    limit: int | None = None,
    cursor: str | None = None,
    agent_id: str | None = None,
    transport_headers=None,
    allow_stdio_env_auth: bool = True,
    resolved_identity=None,
) -> dict:
    """Retrieve system-maintained team memories as text."""
    if not service.get_auth_service().role_control_active():
        from server.auth import ControlPlaneDisabledError

        raise ControlPlaneDisabledError("Shared spaces require role control")
    ctx = build_mcp_context(
        service, {"agent_id": agent_id}, transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth, resolved_identity=resolved_identity,
    )
    with billing_scope(ctx, transport=_billing_transport()):
        return service.search_shared_memory(
            ctx, query=query, space_ids=space_ids, kind=kind, top_k=top_k,
            max_context_tokens=max_context_tokens,
            mode=mode, limit=limit, cursor=cursor,
        )
