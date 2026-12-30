# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""ContextReader — ACL-checked URI reads with canonical L0, L1, L2 and metadata."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from typing import Callable

from core.dreaming_access import ACCESS_KEY
from core.errors import AccessDeniedError, NodeBrokenError, NodeNotFoundError, ValidationError
from core.interfaces import BatchNodeReader, BatchVisibilityReader, ContextFS
from core.models import RequestContext, RetrievedBlock
from core.uri_parser import strip_l2_suffix
from retrieval.identity import canonical_uri
from retrieval.temporal import project_when

logger = logging.getLogger(__name__)
_READ_ERRORS = (AccessDeniedError, PermissionError, NodeNotFoundError, NodeBrokenError, FileNotFoundError)


def is_agent_memory_v1(metadata: dict) -> bool:
    return metadata.get("agent_memory_version") == 1


def canonical_agent_node(node):
    """Read current and legacy Agent bodies through the canonical fields."""
    if not is_agent_memory_v1(node.metadata):
        return node
    from extraction.agent_memory import memory_units, node_memory_fields, render_agent_memory

    fields = node_memory_fields(node)
    grounding = [source for unit in memory_units(node.category, fields)
                 for source in unit.get("grounding", [])]
    return replace(node, content=render_agent_memory(node.category, fields, grounding=grounding),
                   metadata={**node.metadata, "structured_fields": fields, "grounding": grounding})


def agent_unit_revision(metadata: dict, unit_key: str) -> int:
    return metadata.get("agent_memory", {}).get("units", {}).get(unit_key, {}).get("revision", 1)


def project_memory_unit(node, unit_key: str):
    """Project a node already read with ACL into its current reusable unit."""
    from extraction.agent_memory import memory_units, node_memory_fields, render_agent_memory

    if not is_agent_memory_v1(node.metadata):
        review = node.metadata.get("dreaming_review", {})
        fact = review.get("facts", {}).get(unit_key)
        if not fact or review.get("version") != node.metadata.get("version"):
            raise ValueError("Memory unit was not found")
        return replace(node, abstract=fact["abstract"], overview="", content=fact["content"],
                       metadata={**node.metadata, "unit_key": unit_key,
                                 "unit_revision": review["version"],
                                 "grounding": fact["evidence"],
                                 "provenance_ids": fact["provenance_ids"]})
    fields = node_memory_fields(node)
    unit = next((item for item in memory_units(node.category, fields)
                 if item["key"] == unit_key), None)
    if unit is None:
        raise ValueError("Memory unit was not found")
    selected = {**fields, "units": [unit]} if node.category == "tool" else unit
    return replace(
        node, abstract=unit["title"], overview="",
        content=render_agent_memory(node.category, selected, grounding=unit.get("grounding")),
        metadata={**node.metadata, "structured_fields": selected,
                  "unit_key": unit_key, "agent_memory_unit_key": unit_key,
                  "grounding": unit.get("grounding", []),
                  "unit_revision": agent_unit_revision(node.metadata, unit_key)},
    )


def project_active_memory(node, fs, ctx: RequestContext, *, unit_key: str | None = None):
    from service.evidence_lifecycle import ensure_sources_active

    node = ensure_sources_active(node, fs, ctx)
    metadata = node.metadata
    if metadata.get("dreaming_promotion"):
        from commit.dreaming_promotion import promotion_is_supported

        if not promotion_is_supported(fs, node, ctx):
            raise NodeNotFoundError(node.uri)
    review = metadata.get("dreaming_review", {})
    if review and review.get("version") == metadata.get("version"):
        from commit.dreaming import recall_eligible
        from commit.dreaming_facts import visible_facts

        now = datetime.now(UTC)
        if not recall_eligible(metadata, now):
            raise NodeNotFoundError(node.uri)
        facts = review.get("facts", {})
        active = visible_facts(node, now) if facts else {}
        if facts and len(active) < len(facts):
            if not active or (unit_key is not None and unit_key not in active):
                raise NodeNotFoundError(node.uri)
            selected = active.values() if unit_key is None else [active[unit_key]]
            content = "\n\n".join(fact["content"] for fact in selected)
            node = replace(node, metadata={**metadata, "when": project_when(metadata.get("when"), content)})
            if unit_key is None:
                return replace(node, abstract=next(iter(active.values()))["abstract"], overview="",
                               content=content)
    return project_memory_unit(node, unit_key) if unit_key is not None else canonical_agent_node(node)


def memory_result_metadata(node):
    metadata = dict(node.metadata or {})
    metadata.pop(ACCESS_KEY, None)
    metadata.pop("_relations", None)
    review = metadata.get("dreaming_review")
    if review:
        metadata["dreaming_review"] = {key: value for key, value in review.items()
                                       if key not in {"facts", "units"}}
    return metadata


def _defines_batch_at_least_as_specifically(cls, batch_name, scalar_name):
    def owner_index(name):
        return next(i for i, base in enumerate(cls.__mro__) if name in base.__dict__)

    return owner_index(batch_name) <= owner_index(scalar_name)


class ContextReader:
    def __init__(self, fs: ContextFS | None = None, *, storage_backend: str = "agfs") -> None:
        self._fs = fs
        self._storage_backend = storage_backend

    @property
    def uses_native_agfs(self) -> bool:
        from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
        from fs.agfs_adapter.client import NativeAGFSClient

        return (self._storage_backend == "agfs" and isinstance(self._fs, AGFSContextFS)
                and isinstance(self._fs._client, NativeAGFSClient))

    @property
    def uses_dreaming(self) -> bool:
        return getattr(self._fs, "dreaming_enabled", False) is True

    @property
    def supports_batch_visibility(self) -> bool:
        return (self._storage_backend == "sql" and not self.uses_dreaming
                and _defines_batch_at_least_as_specifically(type(self), "visible_uris", "is_visible")
                and isinstance(self._fs, BatchVisibilityReader))

    @property
    def supports_batch_read(self) -> bool:
        return (self._storage_backend == "sql" and not self.uses_dreaming
                and _defines_batch_at_least_as_specifically(type(self), "read_authorized_many", "read_authorized")
                and isinstance(self._fs, BatchNodeReader))

    def visible_uris(self, uris: list[str], ctx: RequestContext) -> set[str]:
        """Return the original hit URIs, including every visible unit of a node."""
        checked = {}
        for uri in dict.fromkeys(uris):
            key = canonical_uri(uri)
            try:
                self._check_acl(key, ctx)
            except _READ_ERRORS:
                continue
            checked[uri] = key
        if not checked:
            return set()
        assert isinstance(self._fs, BatchVisibilityReader)
        active = self._fs.active_uris(list(dict.fromkeys(checked.values())), ctx)
        return {uri for uri, key in checked.items() if key in active}

    def is_visible(self, uri: str, ctx: RequestContext) -> bool:
        """Validate an index hit against the current node status and access scope."""
        uri = canonical_uri(uri)
        try:
            self._check_acl(uri, ctx)
            if self.uses_dreaming:
                self.read_authorized(uri, ctx)
                return True
            exists = getattr(self._fs, "exists", None)
            return bool(exists(uri, ctx)) if callable(exists) else True
        except (AccessDeniedError, PermissionError, NodeNotFoundError, NodeBrokenError, FileNotFoundError):
            return False

    def read(
        self,
        uri: str,
        ctx: RequestContext,
        *,
        unit_key: str | None = None,
        propagate: tuple[type[Exception], ...] = (),
    ) -> RetrievedBlock:
        self._check_acl(uri, ctx)

        block = RetrievedBlock(uri=uri, level_hit="L2")

        if self._fs is None:
            logger.warning("[ContextReader] no ContextFS configured")
            return block

        try:
            # Strip file suffix from L2 URIs (e.g. "/content.md") — read_node
            # expects the directory URI, not the file URI stored in the vector index.
            node = self._fs.read_node(uri.removesuffix("/content.md"), ctx)
        except _READ_ERRORS + propagate:
            raise
        except Exception as exc:
            logger.warning("[ContextReader] read_node failed for %s: %s", uri, exc, exc_info=True)
            return block

        return self._project(uri, node, unit_key, ctx)

    def _batch_nodes(self, requests, ctx, *, errors=None, propagate=()):
        """Collect ordinary read errors per key. Graph reads skip denied keys and propagate store errors."""
        checked = {}
        for key in dict.fromkeys(requests):
            uri, _ = key
            try:
                self._check_acl(uri, ctx)
                checked[key] = strip_l2_suffix(uri)
            except propagate:
                raise
            except Exception as exc:
                if errors is not None:
                    errors[key] = exc
                elif not isinstance(exc, _READ_ERRORS):
                    raise
        if not checked:
            return checked, {}
        try:
            return checked, self._fs.read_nodes(list(dict.fromkeys(checked.values())), ctx)
        except propagate:
            raise
        except Exception as exc:
            if errors is None:
                raise
            logger.warning("[ContextReader] read_nodes failed: %s", exc)
            return checked, None

    def read_many(
        self, requests: list[tuple[str, str | None]], ctx: RequestContext,
        *, propagate: tuple[type[Exception], ...] = (),
    ) -> dict[tuple[str, str | None], RetrievedBlock | Exception]:
        """Keep failures per key unless the caller requests immediate propagation."""
        results: dict[tuple[str, str | None], RetrievedBlock | Exception] = {}
        if callable(getattr(self._fs, "read_nodes", None)):
            read_uris, nodes = self._batch_nodes(requests, ctx, errors=results, propagate=propagate)
            if nodes is not None:
                for (uri, unit_key), read_uri in read_uris.items():
                    try:
                        node = nodes[read_uri]
                        if self.uses_dreaming and isinstance(node, NodeNotFoundError):
                            results[uri, unit_key] = self.read_authorized(uri, ctx, unit_key=unit_key)
                        elif (isinstance(node, _READ_ERRORS + propagate)
                              or (self.uses_dreaming and isinstance(node, Exception))):
                            raise node
                        elif isinstance(node, Exception):
                            logger.warning("[ContextReader] read_node failed for %s: %s", uri, node)
                            results[uri, unit_key] = RetrievedBlock(uri=uri, level_hit="L2")
                        else:
                            results[uri, unit_key] = self._project(uri, node, unit_key, ctx)
                    except propagate:
                        raise
                    except Exception as exc:
                        results[uri, unit_key] = exc
                return results

        read: Callable[..., RetrievedBlock] = self.read
        if self.uses_dreaming:
            read = self.read_authorized
        elif propagate:
            read = partial(self.read, propagate=propagate)
        for uri, unit_key in requests:
            try:
                results[uri, unit_key] = read(uri, ctx, unit_key=unit_key)
            except propagate:
                raise
            except Exception as exc:
                results[uri, unit_key] = exc
        return results

    def _project(self, uri, node, unit_key, ctx, *, strict=False):
        if strict or self.uses_dreaming:
            if node is None:
                raise NodeNotFoundError(uri)
            metadata = node.metadata or {}
            state = metadata.get("status") or metadata.get("lifecycle_status") or metadata.get("visibility") or ""
            if str(state).lower() in {"archived", "deleted", "broken", "retired", "inactive"}:
                raise NodeNotFoundError(uri)
        node = project_active_memory(node, self._fs, ctx, unit_key=unit_key)
        return self._hydrate(uri, node)

    @staticmethod
    def _hydrate(uri, node):
        """Share dev's complete canonical fields across public and graph reads."""
        return RetrievedBlock(uri=uri, level_hit="L2", category=node.category,
            context_type=getattr(node, "context_type", ""),
            owner_space=node.owner_space, abstract=node.abstract, overview=node.overview,
            content_excerpt=node.content, metadata=memory_result_metadata(node),
            has_overview=bool(node.overview), has_content=bool(node.content))

    def read_authorized_many(self, uris: list[str], ctx: RequestContext) -> dict[str, RetrievedBlock]:
        """Hydrate graph references in one snapshot with strict lifecycle checks."""
        checked, nodes = self._batch_nodes([(uri, None) for uri in uris], ctx)
        blocks = {}
        for (uri, _), key in checked.items():
            node = nodes.get(key)
            if isinstance(node, Exception):
                continue
            try:
                blocks[uri] = self._project(uri, node, None, ctx, strict=True)
            except Exception as exc:
                logger.debug("Graph hydration rejected a node (%s)", type(exc).__name__)
        return blocks

    def read_authorized(self, uri: str, ctx: RequestContext, *, unit_key: str | None = None) -> RetrievedBlock:
        """Strict graph hydration: failed/unauthorized reads never yield evidence.

        Reuse dev's canonical ContextFS authorization and Agent body rendering;
        unavailable nodes must fail closed before traversal or injection.
        """
        uri, node = self._authorized_node(uri, ctx)
        return self._project(uri, node, unit_key, ctx, strict=True)

    def ranking_projection(self, uri: str, ctx: RequestContext) -> tuple[RetrievedBlock, bool]:
        uri, node = self._authorized_node(uri, ctx)
        current = self._project(uri, node, None, ctx, strict=True)
        return current, current.content_excerpt != node.content

    def _authorized_node(self, uri, ctx):
        self._check_acl(uri, ctx)
        if self._fs is None:
            raise NodeNotFoundError(uri)
        node_uri = strip_l2_suffix(uri)
        resolve_alias = (getattr(self._fs, "read_dreaming_alias", None)
                         if getattr(self._fs, "dreaming_enabled", False) is True else None)
        node = (resolve_alias if callable(resolve_alias) else self._fs.read_node)(node_uri, ctx)
        if node is None:
            raise NodeNotFoundError(uri)
        if callable(resolve_alias) and node.uri != node_uri:
            self._check_acl(node.uri, ctx)
            uri = node.uri
        metadata = dict(node.metadata or {})
        state = metadata.get("status") or metadata.get("lifecycle_status") or metadata.get("visibility") or ""
        if str(state).lower() in {"archived", "deleted", "broken", "retired", "inactive"}:
            raise NodeNotFoundError(uri)
        return uri, node

    def _check_acl(self, uri: str, ctx: RequestContext) -> None:
        # SECURITY: RequestContext is mandatory for all read operations
        # Per CLAUDE.md §8: "唯一强制注入 RequestContext 的位置是 service 层"
        if ctx is None:
            raise ValidationError("ctx", "RequestContext is required for read operation")

        if ctx.account_id is None or not ctx.account_id.strip():
            raise ValidationError("account_id", "account_id is required for read operation")

        prefix = f"ctx://{ctx.account_id}/"
        if uri.startswith("ctx://") and not uri.startswith(prefix):
            raise AccessDeniedError(uri, ctx.account_id, "account mismatch")

        if uri.startswith(f"{prefix}resources/"):
            return

        # Owner space isolation: strategy depends on storage backend.
        #
        # AGFS mode: strict check — only allow access to the caller's own
        #   user/agent space via ctx.user_id / ctx.agent_id.
        #
        # SQL mode: relaxed check — visible_owner_spaces includes shared
        #   agents resolved by TenantAdminService, so users can read
        #   memories belonging to agents they have been granted access to.
        if self._storage_backend == "sql":
            vos = ctx.visible_owner_spaces
            if vos is not None and len(vos) > 0:
                _owner_match = False
                for space in vos:
                    kind, _, oid = space.partition(":")
                    space_prefix = f"ctx://{ctx.account_id}/{kind}s/{oid}/"
                    if uri.startswith(space_prefix):
                        _owner_match = True
                        break
                if not _owner_match:
                    raise AccessDeniedError(uri, ctx.account_id, "owner_space mismatch")
            else:
                # Fallback: strict owner_id check consistent with sql_context_fs
                if uri.startswith(f"ctx://{ctx.account_id}/users/"):
                    user_prefix = f"ctx://{ctx.account_id}/users/{ctx.user_id}/"
                    if not uri.startswith(user_prefix):
                        raise AccessDeniedError(uri, ctx.account_id, "owner_space mismatch")
                if ctx.agent_id and uri.startswith(f"ctx://{ctx.account_id}/agents/"):
                    agent_prefix = f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/"
                    if not uri.startswith(agent_prefix):
                        raise AccessDeniedError(uri, ctx.account_id, "owner_space mismatch")
        else:
            if uri.startswith(f"ctx://{ctx.account_id}/users/"):
                user_prefix = f"ctx://{ctx.account_id}/users/{ctx.user_id}/"
                if not uri.startswith(user_prefix):
                    raise AccessDeniedError(uri, ctx.account_id, "owner_space mismatch")
            if ctx.agent_id and uri.startswith(f"ctx://{ctx.account_id}/agents/"):
                agent_prefix = f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/"
                if not uri.startswith(agent_prefix):
                    raise AccessDeniedError(uri, ctx.account_id, "owner_space mismatch")
