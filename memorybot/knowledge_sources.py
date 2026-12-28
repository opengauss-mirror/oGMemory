"""Knowledge-base selection over the native catalog and document permissions."""

import hashlib
from contextlib import contextmanager
from dataclasses import asdict
from urllib.parse import urlsplit
from uuid import UUID

from core.document_backend import DocumentBackendError
from core.knowledge_base import KnowledgeBaseContext, user_generation
from memorybot.models import BotError, jsonable


def document_id(ctx, uri):
    parsed = urlsplit(uri)
    prefix = "/resources/doc-"
    if parsed.scheme != "ctx" or parsed.netloc != ctx.account_id or not parsed.path.startswith(prefix):
        return None
    try:
        return UUID(parsed.path[len(prefix):])
    except ValueError:
        return None


def read_template_source(gateway, ctx, scope, uri):
    if document_id(ctx, uri) is None:
        return gateway.read_memory(ctx, uri)
    try:
        return gateway.knowledge_sources().describe(ctx, scope, uri)
    except BotError as exc:
        if exc.code in {"NOT_FOUND", "PERMISSION_DENIED"}:
            raise PermissionError(str(exc)) from exc
        raise


def _chunk_view(source, chunks):
    source = dict(source, text="", chunk_ranges={}, chunk_ids=[])
    for identifier, content in chunks.items():
        start = len(source["text"]) + (2 if source["text"] else 0)
        if start >= 32768:
            break
        text = content[:32768 - start]
        source["text"] += ("\n\n" if source["text"] else "") + text
        source["chunk_ranges"][identifier] = [start, start + len(text)]
        source["chunk_ids"].append(identifier)
    source["sha256"] = hashlib.sha256(source["text"].encode()).hexdigest()
    return source


def merge_source_views(current, incoming):
    if current.get("document_revision") != incoming.get("document_revision"):
        raise BotError("REVISION_CONFLICT", "知识库资料已更新，请重新生成回复", 409)
    first, second = (incoming, current) if incoming.get("source_view") == "document" else (current, incoming)
    chunks = {}
    for source in (first, second):
        ranges = source.get("chunk_ranges", {})
        for identifier in source.get("chunk_ids", list(ranges)):
            start, end = ranges[identifier]
            chunks.setdefault(identifier, source["text"][start:end])
    return _chunk_view({**current, **incoming}, chunks) if chunks else incoming


class KnowledgeSources:
    def __init__(self, memory):
        self.memory = memory
        self.runtime = None

    def context(self, ctx):
        user = next((row for row in self.memory.get_key_manager().get_users(ctx.account_id)
                     if row["user_id"] == ctx.user_id and row.get("status", "active") == "active"), None)
        generation = user_generation(jsonable(user.get("created_at"))) if user else None
        if generation is None:
            raise BotError("PERMISSION_DENIED", "知识库需要有效的执行用户", 403)
        values = asdict(ctx)
        values["user_generation"] = generation
        return KnowledgeBaseContext(**values)

    def catalog(self, ctx):
        if self.memory._cfg.knowledge_base.mode == "local":
            return {"items": [], "available": False, "message": "知识库服务尚未配置，请联系管理员。"}
        if self.runtime is None:
            from server.document_resource_runtime import DocumentResourceRuntime

            self.runtime = DocumentResourceRuntime(
                self.memory._cfg, self.memory._get_shared_sql_pool(), self.memory.get_control_plane_store()
            )
        result = self.runtime.list_knowledge_bases(self.context(ctx))
        return {**result, "available": True}

    def validate(self, ctx, scope):
        selected = scope.get("knowledge_base_ids", [])
        if not selected:
            return
        catalog = self.catalog(ctx)
        if not catalog["available"]:
            raise BotError("DEPENDENCY_UNAVAILABLE", catalog["message"], 503)
        available = {item["id"] for item in catalog["items"]}
        if not set(selected) <= available:
            raise BotError("PERMISSION_DENIED", "所选知识库需要当前用户读取授权", 403)

    @staticmethod
    def _sources(ctx, base_id, hits):
        grouped = {}
        for hit in hits:
            if document_id(ctx, hit.uri) is None:
                continue
            source = grouped.setdefault(hit.uri, {"uri": hit.uri,
                "title": "知识库资料", "text": "", "source_refs": [],
                "owner_space": ctx.user_space_name(), "context_type": "RESOURCE",
                "knowledge_base_id": base_id, "node_version": 1, "chunks": {}})
            source["chunks"].setdefault(hit.chunk_id, hit.content)
        return [_chunk_view({key: value for key, value in source.items() if key != "chunks"}, source["chunks"])
                for source in grouped.values()]

    def search(self, ctx, scope, query):
        self.validate(ctx, scope)
        values = []
        for base_id in scope.get("knowledge_base_ids", []):
            try:
                with self.runtime.open_documents(self.context(ctx), UUID(base_id)) as documents:
                    matches = documents.search_with_references(query[:2000], limit=10)
                    references = {hit.uri: reference for reference, hit in matches}
                    found = self._sources(ctx, base_id, [hit for _, hit in matches])
                    for source in found:
                        reference = references[source["uri"]]
                        source.update(title=reference.resource.filename, document_revision=reference.object_id)
                    found = [source for source in found if resource_selected(ctx, scope, source["uri"])]
                    values.extend(found)
            except DocumentBackendError as exc:
                raise BotError("DEPENDENCY_UNAVAILABLE", "知识库检索暂时不可用，请稍后重试", 503) from exc
        return values

    @contextmanager
    def _document(self, ctx, scope, uri):
        identifier = document_id(ctx, uri)
        if identifier is None:
            raise BotError("NOT_FOUND", "知识库资料不存在", 404)
        if scope is None:
            scope = {"knowledge_base_ids": [item["id"] for item in self.catalog(ctx)["items"]]}
        self.validate(ctx, scope)
        if not resource_selected(ctx, scope, uri):
            raise BotError("PERMISSION_DENIED", "资料超出模板读取范围", 403)
        bases = scope.get("knowledge_base_ids", [])
        if uri in scope.get("resource_ids", []):
            bases = list(dict.fromkeys([*bases, *(item["id"] for item in self.catalog(ctx)["items"])]))
        for base_id in bases:
            with self.runtime.open_documents(self.context(ctx), UUID(base_id)) as documents:
                try:
                    reference = documents.reference(identifier)
                except FileNotFoundError:
                    continue
                yield base_id, documents, reference
                return
        raise BotError("NOT_FOUND", "资料不在当前可读知识库中", 404)

    def describe(self, ctx, scope, uri):
        """Recheck access through catalog metadata during permission and lease checks."""
        with self._document(ctx, scope, uri) as (base_id, _, reference):
            return {"uri": uri, "title": reference.resource.filename,
                    "owner_space": ctx.user_space_name(), "knowledge_base_id": base_id}

    def read(self, ctx, scope, uri):
        with self._document(ctx, scope, uri) as (base_id, documents, reference):
            reference, hits = documents.read_chunks(reference.resource.resource_id, limit=20)
            values = self._sources(ctx, base_id, hits)
            if values:
                return {**values[0], "title": reference.resource.filename,
                        "document_revision": reference.object_id, "source_view": "document"}
        raise BotError("NOT_FOUND", "知识库资料正在建立检索，请稍后重试", 409)


def resource_selected(ctx, scope, uri):
    if "resource_owners" not in scope:
        return True
    return (ctx.user_space_name() in scope["resource_owners"]
            or uri in scope.get("resource_uris", []))
