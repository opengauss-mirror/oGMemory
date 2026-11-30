"""Shared memoryBot source selection and write target policy."""

from __future__ import annotations

from dataclasses import replace
from urllib.parse import urlsplit

from memorybot.models import BotError
from retrieval.owner_scope import canonical_owner_space


def node_uri(uri):
    return uri[:-11] if uri.endswith("/content.md") else uri.rstrip("/")


def with_attached_resources(scope, files):
    """Include this message's selected documents without changing the saved scope."""
    selected = [
        source["uri"]
        for file in files
        for source in (file.get("metadata") or {}).get("memory_sources", [])
    ]
    return {**scope, "resource_ids": list(dict.fromkeys([*scope.get("resource_ids", []), *selected]))}


def uri_owner(ctx, uri):
    parsed = urlsplit(node_uri(uri))
    if parsed.scheme != "ctx" or parsed.netloc != ctx.account_id:
        raise BotError("PERMISSION_DENIED", "来源需属于当前租户", 403)
    parts = parsed.path.strip("/").split("/")
    if len(parts) >= 2 and parts[0] in {"users", "agents"}:
        return parts[0][:-1] + ":" + parts[1]
    return None


def native_owner_spaces(ctx):
    visible = getattr(ctx, "visible_owner_spaces", ())
    if visible:
        return sorted({canonical_owner_space(value) for value in visible})
    owners = {ctx.user_space_name()}
    if getattr(ctx, "agent_id", ""):
        owners.add(ctx.agent_space_name())
    return sorted(owners)


def memory_owners(ctx, scope=None):
    scope = scope or {}
    available = set(native_owner_spaces(ctx))
    if scope.get("memory_scope", "user") == "user":
        available &= {ctx.user_space_name()}
    selected = scope.get("memory_owners")
    if selected is not None:
        available &= {canonical_owner_space(value) for value in selected}
    return sorted(available)


def scoped_context(ctx, scope):
    owners = memory_owners(ctx, scope)
    agent = getattr(ctx, "agent_id", "")
    return replace(
        ctx,
        user_id=ctx.user_id if ctx.user_space_name() in owners else "",
        agent_id=agent if f"agent:{agent}" in owners else "",
        visible_owner_spaces=tuple(owners or ("__memorybot_empty__",)),
    )


def validate_scope(ctx, scope):
    from memorybot.models import Scope

    value = Scope.model_validate(scope).model_dump(exclude_none=True)
    owners = value.get("memory_owners")
    if owners is not None and not set(owners) <= set(native_owner_spaces(ctx)):
        raise BotError("PERMISSION_DENIED", "所选记忆空间需要当前用户读取授权", 403)
    for uri in value.get("resource_ids", []):
        owner = uri_owner(ctx, uri)
        if owner is not None and owner not in native_owner_spaces(ctx):
            raise BotError("PERMISSION_DENIED", "所选资料需要当前用户读取授权", 403)
    return value


def in_scope(value, ctx, scope):
    scope = scope or {}
    if value.get("knowledge_base_id"):
        from memorybot.knowledge_sources import resource_selected

        return ((value["knowledge_base_id"] in scope.get("knowledge_base_ids", [])
                 or value["uri"] in scope.get("resource_ids", []))
                and urlsplit(value["uri"]).netloc == ctx.account_id
                and resource_selected(ctx, scope, value["uri"]))
    owner = canonical_owner_space(value["owner_space"])
    if owner not in native_owner_spaces(ctx):
        return False
    if value.get("context_type", "MEMORY") == "RESOURCE":
        uri = node_uri(value["uri"])
        selected = scope.get("resource_ids")
        if selected is not None and uri not in {node_uri(item) for item in selected}:
            return False
        owners, uris = scope.get("resource_owners"), scope.get("resource_uris")
        if owners is not None or uris is not None:
            return owner in (owners or ()) or uri in {node_uri(item) for item in uris or ()}
        return selected is not None
    return owner in memory_owners(ctx, scope)


def authorize_read(ctx, scope, uri, *, owner_space=None, context_type=None):
    owner = uri_owner(ctx, uri)
    if owner is not None and owner not in native_owner_spaces(ctx):
        raise BotError("PERMISSION_DENIED", "来源需要当前用户读取授权", 403)
    if owner_space is not None:
        canonical = canonical_owner_space(owner_space)
        if canonical not in native_owner_spaces(ctx):
            raise BotError("PERMISSION_DENIED", "来源需要当前用户读取授权", 403)
        owner = canonical
    if scope is None:
        return
    resource = context_type == "RESOURCE" or (
        context_type is None
        and ("/resources/" in uri or "/memories/documents/" in uri)
    )
    if resource:
        selected = {node_uri(item) for item in scope.get("resource_ids", [])}
        if node_uri(uri) not in selected:
            raise BotError("PERMISSION_DENIED", "资料超出会话读取范围", 403)
        owners, uris = scope.get("resource_owners"), scope.get("resource_uris")
        if owners is not None or uris is not None:
            if owner not in (owners or ()) and node_uri(uri) not in {
                node_uri(item) for item in uris or ()
            }:
                raise BotError("PERMISSION_DENIED", "资料超出模板读取范围", 403)
    elif owner not in memory_owners(ctx, scope):
        raise BotError("PERMISSION_DENIED", "记忆超出会话读取范围", 403)


def authorize_write(ctx, uri, *, binding_id=None):
    owner = uri_owner(ctx, uri)
    allowed = set(native_owner_spaces(ctx))
    if binding_id:
        allowed &= {ctx.user_space_name(), ctx.agent_space_name()}
    if owner not in allowed:
        raise BotError("PERMISSION_DENIED", "写入目标需属于当前用户或专用Agent", 403)


def write_context(ctx, *, binding_id=None):
    if not binding_id:
        return ctx
    authorize_write(
        ctx, f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/profile", binding_id=binding_id
    )
    owners = set(native_owner_spaces(ctx)) & {ctx.user_space_name(), ctx.agent_space_name()}
    return replace(
        ctx,
        agent_id=ctx.agent_id if ctx.agent_space_name() in owners else "",
        visible_owner_spaces=tuple(sorted(owners)),
    )
