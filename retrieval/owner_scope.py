# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Owner-space filtering helpers for retrieval stages."""

from __future__ import annotations

from core.enums import ContextType
from core.models import RequestContext, TypedQuery
from core.resource_identity import resource_owner_space


INACCESSIBLE_OWNER_SPACE = "__inaccessible__"


def is_inaccessible_owner_space(owner_space: str | list[str] | None) -> bool:
    if isinstance(owner_space, list):
        return bool(owner_space) and all(space == INACCESSIBLE_OWNER_SPACE for space in owner_space)
    return owner_space == INACCESSIBLE_OWNER_SPACE


def canonical_owner_space(space: str) -> str:
    """Normalize legacy user and agent prefixes while preserving the identifier."""
    for prefix in ("user_", "agent_"):
        if space.startswith(prefix):
            return space.replace(prefix, prefix[:-1] + ":", 1)
    return space


def allowed_owner_space_filter(
    typed_query: TypedQuery,
    ctx: RequestContext,
    *,
    enforce_visible_scope: bool = False,
) -> str | list[str] | None:
    if (
        typed_query.context_type == ContextType.RESOURCE.value
        and typed_query.resource_type == "code"
    ):
        return resource_owner_space(ctx.account_id)
    if not enforce_visible_scope:
        return typed_query.owner_space

    visible_spaces = expand_owner_space_aliases(list(getattr(ctx, "visible_owner_spaces", ()) or []))
    authorized_spaces = visible_spaces or _default_owner_spaces(ctx)

    if typed_query.owner_space:
        requested = (
            list(typed_query.owner_space)
            if isinstance(typed_query.owner_space, list)
            else [typed_query.owner_space]
        )
        requested = expand_owner_space_aliases(requested)
        allowed = [space for space in requested if space in authorized_spaces]
        if not allowed:
            return INACCESSIBLE_OWNER_SPACE
        return _compact_owner_spaces(allowed)

    return authorized_spaces or INACCESSIBLE_OWNER_SPACE


def _default_owner_spaces(ctx: RequestContext) -> list[str]:
    spaces: list[str] = []
    if ctx.user_id:
        spaces.extend([ctx.user_space_name(), f"user_{ctx.user_id}"])
    if ctx.agent_id:
        spaces.extend([ctx.agent_space_name(), f"agent_{ctx.agent_id}"])
    return spaces


def expand_owner_space_aliases(spaces: list[str]) -> list[str]:
    expanded: list[str] = []
    seen: set[str] = set()
    for space in spaces:
        for alias in _owner_space_aliases(space):
            if alias not in seen:
                expanded.append(alias)
                seen.add(alias)
    return expanded


def visible_agent_ids(ctx: RequestContext) -> list[str]:
    ids: set[str] = set()
    for space in expand_owner_space_aliases(list(getattr(ctx, "visible_owner_spaces", ()) or [])):
        if space.startswith("agent:"):
            agent_id = space.split(":", 1)[1]
            if agent_id:
                ids.add(agent_id)
    return sorted(ids)


def retrieval_owner_roots(
    ctx: RequestContext, *, single_agent: bool, trailing_slash: bool,
) -> tuple[list[str], list[str], list[str]]:
    """Select the user's root and allowed Agent roots without widening visibility."""
    visible = {canonical_owner_space(space) for space in ctx.visible_owner_spaces}
    user_id = ctx.user_id if ctx.user_id and (not visible or ctx.user_space_name() in visible) else ""
    if single_agent:
        agent_ids = [ctx.agent_id] if ctx.agent_id and (not visible or ctx.agent_space_name() in visible) else []
    else:
        agent_ids = visible_agent_ids(ctx)
        if not agent_ids and ctx.agent_id and not visible:
            agent_ids = [ctx.agent_id]
    account = f"ctx://{ctx.account_id}"
    suffix = "/" if trailing_slash else ""
    user_roots = [f"{account}/users/{user_id}/memories{suffix}"] if user_id else []
    agent_memory_roots = [f"{account}/agents/{agent_id}/memories{suffix}" for agent_id in agent_ids]
    agent_skill_roots = [f"{account}/agents/{agent_id}/skills{suffix}" for agent_id in agent_ids]
    return user_roots, agent_memory_roots, agent_skill_roots


def _owner_space_aliases(space: str) -> list[str]:
    if not isinstance(space, str) or not space:
        return []
    aliases = [space]
    if space.startswith("user:"):
        aliases.append(f"user_{space.split(':', 1)[1]}")
    elif space.startswith("user_"):
        aliases.append(f"user:{space.split('_', 1)[1]}")
    elif space.startswith("agent:"):
        aliases.append(f"agent_{space.split(':', 1)[1]}")
    elif space.startswith("agent_"):
        aliases.append(f"agent:{space.split('_', 1)[1]}")
    return aliases


def _compact_owner_spaces(spaces: list[str]) -> str | list[str]:
    compacted: list[str] = []
    seen: set[str] = set()
    for space in spaces:
        if space in seen:
            continue
        compacted.append(space)
        seen.add(space)
    return compacted if len(compacted) > 1 else compacted[0]


def visible_owner_spaces(ctx: RequestContext) -> list[str]:
    return list(dict.fromkeys(ctx.visible_owner_spaces or ()))

def validate_owner_filter(
    requested: str | list[str] | None,
    ctx: RequestContext,
    *,
    require: bool = True,
) -> str | list[str] | None:
    """Validate an explicit filter or derive it from visible owner grants."""
    visible = visible_owner_spaces(ctx)
    visible_set = set(visible)
    if requested is not None:
        values = [requested] if isinstance(requested, str) else list(requested)
        if getattr(ctx, "acl_enforced", False) or visible_set:
            unauthorized = [value for value in values if value not in visible_set]
            if unauthorized:
                raise PermissionError(
                    f"owner_space access denied: {unauthorized} not in "
                    f"visible_owner_spaces {visible}"
                )
        return requested
    if visible:
        return visible
    if require:
        raise ValueError(
            "owner_space filter required: neither a requested owner nor "
            "visible_owner_spaces is set"
        )
    return None


def candidate_owner_spaces(owner_scope: str, ctx: RequestContext) -> list[str]:
    """Return ordered authorized spaces for a user- or agent-owned candidate."""
    primary = (
        ctx.user_space_name() if owner_scope == "user" else ctx.agent_space_name()
    )
    visible = visible_owner_spaces(ctx)
    ordered = list(dict.fromkeys((primary, *visible)))
    if not getattr(ctx, "acl_enforced", False):
        return ordered
    return [space for space in ordered if space in set(visible)]
