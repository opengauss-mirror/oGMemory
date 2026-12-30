# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""oGMemory MCP resource URI parsing and rendering."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urlparse

from core.errors import NodeNotFoundError
from core.memory_names import is_safe_memory_key
from core.models import ContextNode, RequestContext
from retrieval.context_reader import project_active_memory
from server.mcp_security import (
    UNTRUSTED_DATA_NOTICE,
    is_not_found_or_not_visible_error,
    raise_not_found_or_not_visible,
)
from server.payload_limits import configured_max_response_chars


@dataclass(frozen=True)
class MemoryTypeSpec:
    public_type: str
    internal_category: str
    directory: str
    owner: str


MEMORY_TYPES: dict[str, MemoryTypeSpec] = {
    "fact": MemoryTypeSpec("fact", "fact", "facts", "user"),
    "profile": MemoryTypeSpec("profile", "profile", "profile", "user"),
    "preference": MemoryTypeSpec("preference", "preference", "preferences", "user"),
    "entity": MemoryTypeSpec("entity", "entity", "entities", "user"),
    "event": MemoryTypeSpec("event", "event", "events", "user"),
    "case": MemoryTypeSpec("case", "case", "cases", "user"),
    "pattern": MemoryTypeSpec("pattern", "pattern", "patterns", "user"),
    "skill": MemoryTypeSpec("skill", "skill", "skills", "agent"),
    "tool_memory": MemoryTypeSpec("tool_memory", "tool", "tools", "agent"),
    "tool_evidence": MemoryTypeSpec("tool_evidence", "tool", "tool_units", "agent"),
    "experience": MemoryTypeSpec("experience", "experience", "experiences", "agent"),
    "session_summary": MemoryTypeSpec(
        "session_summary", "session_summary", "session_summaries", "user"
    ),
    "session_archive": MemoryTypeSpec(
        "session_archive", "session_archive", "session_archives", "user"
    ),
}

_INTERNAL_TO_PUBLIC = {
    spec.internal_category: spec.public_type for spec in reversed(MEMORY_TYPES.values())
}
_DIRECTORY_TO_PUBLIC = {
    spec.directory: spec.public_type for spec in MEMORY_TYPES.values()
}
_HIDDEN_RESOURCE_TYPES = {"session_summary", "session_archive"}

_WRITE_TOOLSETS = {"read-write", "read_write", "readwrite", "all", "full"}
_DELETE_TOOLSETS = {"all", "full"}
_READ_ONLY_TOOLSETS = {"read-only", "read_only", "readonly"}
_CODE_TOOLSETS = {"code", "search-edit"}


@dataclass(frozen=True)
class ParsedOgMemoryUri:
    kind: str
    memory_type: str | None = None
    memory_id: str | None = None
    owner_scope: str | None = None
    skill_source: str | None = None
    skill_path: str | None = None


def parse_ogmemory_uri(uri: str) -> ParsedOgMemoryUri:
    _validate_public_uri_text(uri)
    parsed = urlparse(uri)
    if parsed.scheme != "ogmemory":
        raise ValueError("Only ogmemory:// URIs are accepted")

    parts = [parsed.netloc, *[p for p in parsed.path.split("/") if p]]
    if parts == ["status"]:
        return ParsedOgMemoryUri(kind="status")
    if parts == ["types"]:
        return ParsedOgMemoryUri(kind="types")
    if parts == ["skills"]:
        return ParsedOgMemoryUri(kind="collection", memory_type="skill")
    if len(parts) >= 4 and parts[:2] == ["skills", "imported"]:
        skill_name = unquote(parts[2])
        skill_path = "/".join(unquote(part) for part in parts[3:])
        if not skill_name or not skill_path:
            raise ValueError("Skill name and package file path must not be empty")
        return ParsedOgMemoryUri(
            kind="skill_file",
            memory_type="skill",
            memory_id=skill_name,
            skill_source="imported",
            skill_path=skill_path,
        )
    skill_source = None
    skill_name = None
    if len(parts) == 2 and parts[0] == "skills":
        skill_source, skill_name = "generated", parts[1]
    elif len(parts) == 3 and parts[0] == "skills":
        skill_source, skill_name = parts[1], parts[2]
    if skill_source in {"generated", "imported"} and skill_name is not None:
        memory_id = unquote(skill_name)
        if not memory_id:
            raise ValueError("Skill name must not be empty")
        return ParsedOgMemoryUri(
            kind="item",
            memory_type="skill",
            memory_id=memory_id,
            skill_source=skill_source,
        )
    if len(parts) in (2, 3, 4) and parts[0] == "memories":
        memory_type = parts[1]
        if memory_type not in MEMORY_TYPES:
            raise ValueError(f"Unknown memory type: {memory_type}")
        if len(parts) == 2:
            return ParsedOgMemoryUri(kind="collection", memory_type=memory_type)
        if len(parts) == 4:
            owner_scope = parts[2]
            if memory_type != "pattern" or owner_scope != "agent":
                raise ValueError(f"Unsupported ogmemory URI: {uri}")
            memory_id = unquote(parts[3])
            if not memory_id:
                raise ValueError("Memory id must not be empty")
            return ParsedOgMemoryUri(
                kind="item",
                memory_type=memory_type,
                memory_id=memory_id,
                owner_scope=owner_scope,
            )
        memory_id = unquote(parts[2])
        if not memory_id:
            raise ValueError("Memory id must not be empty")
        return ParsedOgMemoryUri(kind="item", memory_type=memory_type, memory_id=memory_id)
    raise ValueError(f"Unsupported ogmemory URI: {uri}")


def external_to_internal_uri(uri: str, ctx: RequestContext) -> str:
    parsed = parse_ogmemory_uri(uri)
    if parsed.kind != "item" or not parsed.memory_type or not parsed.memory_id:
        raise ValueError(f"URI does not reference a single memory: {uri}")
    if parsed.memory_type != "skill" and not is_safe_memory_key(parsed.memory_id):
        raise ValueError("Invalid memory id")
    spec = MEMORY_TYPES[parsed.memory_type]
    memory_id = parsed.memory_id

    if parsed.memory_type == "profile":
        if parsed.memory_id != "self":
            raise ValueError("profile memory id must be 'self'")
        return f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/profile"

    if parsed.memory_type == "skill":
        if not ctx.agent_id:
            raise ValueError("agent_id is required for skill memories")
        if parsed.skill_source not in {"generated", "imported"}:
            raise ValueError("skill source is required")
        return (
            f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/skills/"
            f"{parsed.skill_source}/{quote(memory_id, safe='')}"
        )

    if parsed.memory_type == "pattern" and parsed.owner_scope == "agent":
        if not ctx.agent_id:
            raise ValueError("agent_id is required for agent pattern memories")
        return f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/memories/{spec.directory}/{memory_id}"

    if spec.owner == "agent":
        if not ctx.agent_id:
            raise ValueError(f"agent_id is required for {parsed.memory_type} memories")
        return f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/memories/{spec.directory}/{memory_id}"

    return f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/{spec.directory}/{memory_id}"


def external_to_internal_uri_candidates(uri: str, ctx: RequestContext) -> list[str]:
    primary = external_to_internal_uri(uri, ctx)
    parsed = parse_ogmemory_uri(uri)
    candidates = [primary]
    encoded_id = quote(parsed.memory_id, safe="") if parsed.memory_id else ""
    encoded_ids = dict.fromkeys([
        encoded_id,
        re.sub(r"%[0-9A-F]{2}", lambda match: match.group().lower(), encoded_id),
    ])
    if parsed.memory_type != "skill" and encoded_id != parsed.memory_id:
        candidates.extend(f"{primary.rsplit('/', 1)[0]}/{name}" for name in encoded_ids)
    if (
        parsed.kind == "item"
        and parsed.memory_type == "pattern"
        and parsed.owner_scope is None
        and ctx.agent_id
        and parsed.memory_id
    ):
        legacy_agent_uri = f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/memories/patterns/{parsed.memory_id}"
        if legacy_agent_uri not in candidates:
            candidates.append(legacy_agent_uri)
        if encoded_id != parsed.memory_id:
            candidates.extend(f"{legacy_agent_uri.rsplit('/', 1)[0]}/{name}" for name in encoded_ids)
    return candidates


def iter_internal_uri_candidates(
    uri: str, ctx: RequestContext, context_fs: Any = None,
) -> Iterator[str]:
    candidates = external_to_internal_uri_candidates(uri, ctx)
    parsed = parse_ogmemory_uri(uri)
    if parsed.memory_type in {"skill", "profile"} or not hasattr(context_fs, "list_children"):
        yield from candidates
        return
    by_owner: dict[str, list[str]] = {}
    for candidate in candidates:
        by_owner.setdefault(candidate.rsplit("/", 1)[0], []).append(candidate)
    for base_uri, owner_candidates in by_owner.items():
        yield from _owner_candidates(base_uri, owner_candidates, parsed.memory_id, ctx, context_fs)


def _owner_candidates(base_uri, owner_candidates, memory_id, ctx, context_fs, *, list_physical=None):
    yield from owner_candidates
    if not hasattr(context_fs, "list_children"):
        return
    try:
        children = (list_physical or context_fs.list_children)(base_uri, ctx)
    except Exception as exc:
        if is_not_found_or_not_visible_error(exc):
            return
        raise
    matches = {
        child for child in children
        if child.rsplit("/", 1)[0] == base_uri
        and child not in owner_candidates
        and unquote(child.rsplit("/", 1)[1]) == memory_id
        # A physical listing includes inactive entries. Check only matching names.
        and (list_physical is None or context_fs.exists(child, ctx))
    }
    if len(matches) > 1:
        raise ValueError("Ambiguous historical memory id")
    yield from matches


def read_projected_node(context_fs, read_node, uri, ctx, *, unit_key=None):
    resolve_alias = (getattr(type(context_fs), "read_dreaming_alias", None)
                     if getattr(context_fs, "dreaming_enabled", False) is True else None)
    node = resolve_alias(context_fs, uri, ctx) if resolve_alias else read_node(uri, ctx)
    return project_active_memory(node, context_fs, ctx, unit_key=unit_key)


def read_case_node(uri, ctx, context_fs, read_node, *, owner_agent_id=None, owner_scope=None, unit_key=None):
    """Use the existing name lookup in each authorized case directory."""
    from retrieval.owner_scope import visible_agent_ids

    user_uris = external_to_internal_uri_candidates(uri, ctx)
    user_dir, memory_id = user_uris[0].rsplit("/", 1)
    names = [candidate.rsplit("/", 1)[1] for candidate in user_uris]
    owner_dirs = [user_dir]
    if owner_scope != "user":
        agents = visible_agent_ids(ctx) if ctx.visible_owner_spaces else [ctx.agent_id]
        if owner_agent_id is not None:
            if owner_agent_id not in agents:
                raise PermissionError("not_found_or_not_visible")
            agents = [owner_agent_id]
            owner_dirs = []
        owner_dirs.extend(f"ctx://{ctx.account_id}/agents/{agent}/memories/cases" for agent in agents if agent)

    found = None
    list_physical = getattr(context_fs, "list_children_including_inactive", None)
    for directory in owner_dirs:
        exact = [f"{directory}/{name}" for name in names]
        for candidate in _owner_candidates(directory, exact, memory_id, ctx, context_fs, list_physical=list_physical):
            try:
                node = read_projected_node(context_fs, read_node, candidate, ctx, unit_key=unit_key)
            except Exception as exc:
                if not is_not_found_or_not_visible_error(exc):
                    raise
                continue
            if found is not None:
                raise ValueError("Ambiguous case URI: multiple visible owners match")
            found = node
            break
    if found is None:
        raise NodeNotFoundError(uri)
    return found


def case_owner_fields(node_uri: str) -> dict[str, str]:
    parts = node_uri.removeprefix("ctx://").split("/")
    if len(parts) >= 6 and parts[3:5] == ["memories", "cases"]:
        if parts[1] == "users":
            return {"owner_scope": "user"}
        if parts[1] == "agents":
            return {"owner_agent_id": parts[2]}
    return {}


def internal_to_external_uri(uri: str, *, category: str = "") -> str:
    clean_uri = uri.removesuffix("/content.md").rstrip("/")
    if not clean_uri.startswith("ctx://"):
        raise ValueError("Internal URI must use ctx://")

    parts = clean_uri.split("/")
    if len(parts) < 6:
        raise ValueError(f"Unsupported internal URI: {uri}")

    if "/skills/generated/" in clean_uri or "/skills/imported/" in clean_uri:
        source = parts[-2]
        memory_id = unquote(parts[-1])
        return f"ogmemory://skills/{source}/{quote(memory_id, safe='')}"
    if "/skills/" in clean_uri:
        memory_id = unquote(parts[-1])
        return f"ogmemory://skills/generated/{quote(memory_id, safe='')}"

    if "/memories/profile" in clean_uri:
        return "ogmemory://memories/profile/self"

    if "/memories/" not in clean_uri:
        raise ValueError(f"Unsupported internal URI: {uri}")

    memory_index = parts.index("memories")
    if len(parts) <= memory_index + 2:
        raise ValueError(f"Internal URI does not reference a memory item: {uri}")
    directory = parts[memory_index + 1]
    memory_id = unquote(parts[memory_index + 2])
    public_type = _DIRECTORY_TO_PUBLIC.get(directory)
    if not public_type and category:
        public_type = _INTERNAL_TO_PUBLIC.get(category, category)
    if not public_type:
        raise ValueError(f"Unknown internal memory directory: {directory}")
    owner_scope = parts[memory_index - 2] if memory_index >= 2 else ""
    if public_type == "pattern" and owner_scope == "agents":
        return f"ogmemory://memories/pattern/agent/{quote(memory_id, safe='')}"
    return f"ogmemory://memories/{public_type}/{quote(memory_id, safe='')}"


def external_id_from_uri(uri: str) -> str:
    parsed = parse_ogmemory_uri(uri)
    return parsed.memory_id or ""


def public_type_from_internal(category: str, uri: str = "") -> str:
    if uri:
        try:
            parsed = parse_ogmemory_uri(internal_to_external_uri(uri, category=category))
            return parsed.memory_type or category
        except Exception:
            pass
    return _INTERNAL_TO_PUBLIC.get(category, category)


def render_status_resource(service: Any) -> dict[str, Any]:
    cfg = service._cfg
    write_enabled = mcp_write_tools_enabled(cfg)
    delete_enabled = mcp_delete_tools_enabled(cfg)
    code_edit_enabled = mcp_code_edit_tools_enabled(cfg)
    return {
        "status": "ok",
        "transport": "mcp",
        "toolsets": {
            "read_only": True,
            "write": write_enabled,
            "delete": delete_enabled,
            "code_edit": code_edit_enabled,
            "runtime": False,
            "diagnostic": False,
        },
    }


def render_types_resource(service: Any) -> dict[str, Any]:
    cfg = service._cfg
    write_enabled = mcp_write_tools_enabled(cfg)
    delete_enabled = mcp_delete_tools_enabled(cfg)
    return {
        "types": [
            {
                "type": spec.public_type,
                "owner": spec.owner,
                "writable_type": spec.public_type not in {"profile"},
                "write_tool_enabled": write_enabled,
                "deletable_type": spec.public_type not in {"profile", "skill"},
                "delete_tool_enabled": delete_enabled,
            }
            for spec in MEMORY_TYPES.values()
            if spec.public_type not in _HIDDEN_RESOURCE_TYPES
        ]
    }


def render_resource(service: Any, uri: str, ctx: RequestContext) -> dict[str, Any]:
    parsed = parse_ogmemory_uri(uri)
    if parsed.kind == "status":
        return render_status_resource(service)
    if parsed.kind == "types":
        return render_types_resource(service)
    if parsed.kind == "collection" and parsed.memory_type:
        return render_collection_resource(service, parsed.memory_type, ctx)
    if parsed.kind == "skill_file" and parsed.memory_id and parsed.skill_path:
        try:
            payload = service.read_managed_skill_file(
                ctx, parsed.memory_id, parsed.skill_path
            )
            payload["untrusted_data_notice"] = UNTRUSTED_DATA_NOTICE
            return _truncate_payload(
                payload, configured_max_response_chars(service)
            )
        except Exception as exc:
            raise_not_found_or_not_visible(exc)
            raise
    if parsed.kind == "item":
        return render_item_resource(service, uri, ctx)
    raise ValueError(f"Unsupported resource URI: {uri}")


def render_collection_resource(
    service: Any,
    memory_type: str,
    ctx: RequestContext,
) -> dict[str, Any]:
    spec = MEMORY_TYPES[memory_type]
    limit = int(getattr(service._cfg, "mcp_collection_limit", 50))
    memories: list[dict[str, Any]] = []

    try:
        if memory_type == "skill":
            published = service.list_published_skills(ctx, limit=min(limit, 100))
            memories.extend(
                {
                    "uri": (
                        f"ogmemory://skills/"
                        f"{row.get('source') or 'generated'}/"
                        f"{quote(row['name'], safe='')}"
                    ),
                    "type": "skill",
                    "id": row["name"],
                    "source": row.get("source") or "generated",
                    "abstract": row.get("description", ""),
                    "updated_at": row.get("updated_at", ""),
                    "has_content": True,
                }
                for row in published.get("skills", [])
            )
            collection_truncated = bool(published.get("truncated", False))
            next_cursor = published.get("next_cursor")
        else:
            collection_truncated = False
            next_cursor = None
            fetch_limit = limit + 1
            context_fs = service._get_context_fs()
            if memory_type == "profile":
                internal_uri = f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/profile"
                if context_fs.exists(internal_uri, ctx):
                    try:
                        node = project_active_memory(context_fs.read_node(internal_uri, ctx), context_fs, ctx)
                    except NodeNotFoundError:
                        pass
                    else:
                        memories.append(_node_summary(node))
            elif memory_type == "pattern":
                user_base = f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/patterns"
                memories.extend(_list_node_summaries(context_fs, user_base, ctx, fetch_limit))
                if ctx.agent_id and len(memories) < fetch_limit:
                    agent_base = f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/memories/patterns"
                    memories.extend(
                        _list_node_summaries(context_fs, agent_base, ctx, fetch_limit - len(memories))
                    )
            else:
                owner_path = "agents" if spec.owner == "agent" else "users"
                owner_id = ctx.agent_id if spec.owner == "agent" else ctx.user_id
                if owner_id:
                    base_uri = f"ctx://{ctx.account_id}/{owner_path}/{owner_id}/memories/{spec.directory}"
                    memories.extend(_list_node_summaries(context_fs, base_uri, ctx, fetch_limit))
            collection_truncated = len(memories) > limit
            memories = memories[:limit]
    except Exception as exc:
        raise_not_found_or_not_visible(exc)

    payload = {
        "uri": "ogmemory://skills" if memory_type == "skill" else f"ogmemory://memories/{memory_type}",
        "type": memory_type,
        "memories": memories,
        "truncated": collection_truncated,
        "untrusted_data_notice": UNTRUSTED_DATA_NOTICE,
    }
    if next_cursor:
        payload["next_cursor"] = next_cursor
    return _truncate_collection_payload(payload, configured_max_response_chars(service))


def render_item_resource(service: Any, uri: str, ctx: RequestContext) -> dict[str, Any]:
    parsed = parse_ogmemory_uri(uri)
    if parsed.memory_type == "skill" and parsed.memory_id:
        try:
            source = parsed.skill_source or "generated"
            node = service.read_published_skill(ctx, parsed.memory_id, source=source)
            return _truncate_payload(
                _node_detail(node),
                configured_max_response_chars(service),
            )
        except Exception as exc:
            raise_not_found_or_not_visible(exc)
            raise

    last_exc: Exception | None = None
    try:
        context_fs = service._get_context_fs()
        if parsed.memory_type == "case":
            node = read_case_node(uri, ctx, context_fs, context_fs.read_node)
            return _truncate_payload(_node_detail(node), configured_max_response_chars(service))
        for internal_uri in iter_internal_uri_candidates(uri, ctx, context_fs):
            try:
                node = read_projected_node(context_fs, context_fs.read_node, internal_uri, ctx)
                return _truncate_payload(
                    _node_detail(node),
                    configured_max_response_chars(service),
                )
            except Exception as exc:
                if not is_not_found_or_not_visible_error(exc):
                    raise
                last_exc = exc
                continue
    except Exception as exc:
        raise_not_found_or_not_visible(exc)
        raise
    if last_exc is not None:
        raise_not_found_or_not_visible(last_exc)
    raise ValueError(f"Unsupported resource URI: {uri}")


def _node_summary(node: ContextNode) -> dict[str, Any]:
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


def visible_memory_nodes(context_fs, base_uri, ctx, limit, *, after_uri=None):
    """Fill a public page after excluding revoked deterministic memories."""
    order_key = getattr(context_fs, "list_node_order_key", lambda uri: uri)
    cursor = order_key(after_uri) if after_uri else None
    visible = []
    scanned = 0
    while len(visible) < limit:
        remaining = limit - len(visible)
        if hasattr(context_fs, "list_node_summaries_page"):
            nodes = context_fs.list_node_summaries_page(base_uri, ctx, limit=remaining, after_uri=cursor)
        elif hasattr(context_fs, "list_node_summaries"):
            nodes = context_fs.list_node_summaries(base_uri, ctx, scanned + remaining)
            nodes = nodes[scanned:]
        else:
            uris = [uri for uri in sorted(context_fs.list_children(base_uri, ctx), key=order_key)
                    if cursor is None or order_key(uri) > cursor][:remaining]
            nodes = [context_fs.read_node(uri, ctx) for uri in uris]
        for node in nodes:
            if cursor is not None and order_key(node.uri) <= cursor:
                continue
            try:
                visible.append(project_active_memory(node, context_fs, ctx))
            except NodeNotFoundError:
                pass
        if len(nodes) < remaining:
            break
        scanned += len(nodes)
        cursor = max(cursor or "", order_key(nodes[-1].uri))
    return visible


def _list_node_summaries(context_fs: Any, base_uri: str, ctx: RequestContext, limit: int) -> list[dict[str, Any]]:
    return [_node_summary(node) for node in visible_memory_nodes(context_fs, base_uri, ctx, limit)]


def _node_detail(node: ContextNode) -> dict[str, Any]:
    from retrieval.context_reader import canonical_agent_node
    node = canonical_agent_node(node)
    external_uri = internal_to_external_uri(node.uri, category=node.category)
    return {
        "uri": external_uri,
        "type": public_type_from_internal(node.category, node.uri),
        "id": external_id_from_uri(external_uri),
        "abstract": node.abstract,
        "overview": node.overview,
        "content": node.content,
        "metadata": {
            "created_at": node.metadata.get("created_at", ""),
            "updated_at": node.metadata.get("updated_at", ""),
            "version": node.metadata.get("version", 1),
        },
        "untrusted_data_notice": UNTRUSTED_DATA_NOTICE,
    }


def _validate_public_uri_text(uri: str) -> None:
    if not uri or not isinstance(uri, str):
        raise ValueError("URI must be a non-empty string")
    if uri.startswith("ctx://"):
        raise ValueError("Internal ctx:// URIs are not accepted")
    if any(char.isspace() for char in uri) or "?" in uri or "#" in uri:
        raise ValueError("Invalid URI")
    if re.search(r"%(?![0-9a-fA-F]{2})", uri):
        raise ValueError("Invalid percent escape in URI")
    decoded = unquote(uri, errors="strict")
    if any(ord(char) < 32 or ord(char) == 127 for char in decoded):
        raise ValueError("Control characters are not accepted in URIs")
    if "//" in urlparse(uri).path or urlparse(uri).path.endswith("/"):
        raise ValueError("Empty URI path segments are not accepted")
    if "\\" in uri or any(
        unquote(part) in {".", ".."} for part in urlparse(uri).path.split("/")
    ):
        raise ValueError("Invalid URI")
    lowered = uri.lower()
    if "%2f" in lowered or "%5c" in lowered:
        raise ValueError("Encoded path separators are not accepted")


def mcp_write_tools_enabled(cfg: Any) -> bool:
    toolset = _normalized_toolset(cfg)
    if toolset in _CODE_TOOLSETS:
        return False
    return toolset in _WRITE_TOOLSETS or bool(
        getattr(cfg, "mcp_enable_write_tools", False)
    )


def mcp_delete_tools_enabled(cfg: Any) -> bool:
    toolset = _normalized_toolset(cfg)
    if toolset in _CODE_TOOLSETS:
        return False
    return toolset in _DELETE_TOOLSETS or bool(
        getattr(cfg, "mcp_enable_delete_tools", False)
    )


def mcp_code_edit_tools_enabled(cfg: Any) -> bool:
    """Return the source-edit capability state; search-edit always includes it."""

    return mcp_search_edit(cfg) or bool(getattr(cfg, "mcp_enable_code_edit_tools", False))


def mcp_search_edit(cfg: Any) -> bool:
    return _normalized_toolset(cfg) == "search-edit"


def mcp_code_toolset_enabled(cfg: Any) -> bool:
    """Return whether MCP exposes the isolated code-oriented tool surface."""

    return _normalized_toolset(cfg) in _CODE_TOOLSETS


def _normalized_toolset(cfg: Any) -> str:
    toolset = str(getattr(cfg, "mcp_default_toolset", "read-only") or "read-only").strip().lower()
    if toolset in _READ_ONLY_TOOLSETS | _WRITE_TOOLSETS | _DELETE_TOOLSETS | _CODE_TOOLSETS:
        return toolset
    raise ValueError("mcp_default_toolset must be read-only, read-write, all, full, code, or search-edit")


def _truncate_payload(payload: dict[str, Any], max_chars: int) -> dict[str, Any]:
    remaining = max_chars
    truncated = bool(payload.get("truncated", False))
    result: dict[str, Any] = {}
    for key, value in payload.items():
        if isinstance(value, str) and key in {
            "abstract",
            "overview",
            "content",
            "content_base64",
        }:
            field_budget = remaining
            if key == "content_base64":
                field_budget -= field_budget % 4
            if len(value) > field_budget:
                result[key] = value[: max(0, field_budget)]
                truncated = True
                remaining = 0
            else:
                result[key] = value
                remaining -= len(value)
        else:
            result[key] = value
    result["truncated"] = truncated
    return result


def _truncate_collection_payload(payload: dict[str, Any], max_chars: int) -> dict[str, Any]:
    remaining = max_chars
    truncated = bool(payload.get("truncated", False))
    result = dict(payload)
    truncated_memories: list[dict[str, Any]] = []
    for memory in payload.get("memories", []):
        if remaining <= 0:
            truncated = True
            break
        row = dict(memory)
        abstract = row.get("abstract")
        if isinstance(abstract, str):
            if len(abstract) > remaining:
                row["abstract"] = abstract[: max(0, remaining)]
                truncated = True
                remaining = 0
            else:
                remaining -= len(abstract)
        truncated_memories.append(row)
    result["memories"] = truncated_memories
    result["truncated"] = truncated
    return result
