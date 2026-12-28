"""Whole-library selection with native SQL catalog and document access checks."""

import json
from contextlib import nullcontext
from uuid import uuid4

import pytest
import yaml

from core.knowledge_base import KnowledgeBase, KnowledgeBaseGrant
from core.resource_models import ResourceChunk
from core.tenant_scope import DBTenantScope, tenant_scope
from memorybot.models import Scope
from memorybot.templates import TemplateRegistry
from providers.resource_store.ragflow import RagFlowDocumentRef
from providers.resource_store.ragflow_backend import RagFlowDocumentBackend
from providers.unified_config import ExternalKnowledgeBaseConfig, KnowledgeBaseConfig
from tests.integration.test_memorybot_identity_http import (
    complete_task,
    register,
)
from tests.integration.test_memorybot_identity_http import (
    identity_http as identity_http,
)
from tests.integration.test_memorybot_runtime import runtime as runtime

pytestmark = pytest.mark.integration


class IndexedDocuments:
    def __init__(self):
        self.documents = {}

    def upload(self, resource, content, *, dataset_id):
        ref = RagFlowDocumentRef(resource, dataset_id, uuid4().hex)
        self.documents[ref.document_id] = (ref, content.decode())
        return ref

    def start_indexing(self, ref):
        return None

    def delete(self, ref):
        return int(self.documents.pop(ref.document_id, None) is not None)

    def list_chunks(self, ref, *, limit):
        return [ResourceChunk(ref.resource.uri, f"chunk-{index}", text, index)
                for index, text in enumerate(self.documents[ref.document_id][1].split("\n\n"), 1)][:limit]

    def search(self, query, refs, *, limit):
        hits = [ResourceChunk(ref.resource.uri, f"chunk-{index}", text, index)
                for ref in refs for index, text in enumerate(self.documents[ref.document_id][1].split("\n\n"), 1)]
        return hits[:limit]

    def search_dataset(self, query, namespace, resolve, *, limit):
        ids = [identifier for identifier, (ref, _) in self.documents.items() if ref.dataset_id == namespace]
        active = resolve(ids)
        refs = [self.documents[identifier][0] for identifier in ids if identifier in active]
        return self.search(query, refs, limit=limit)


@pytest.fixture
def knowledge(identity_http, runtime, monkeypatch):
    http, service, headers, user_key = identity_http
    identity = register(http, headers)
    runtime.memory._cfg.knowledge_base = KnowledgeBaseConfig(mode="external", external=ExternalKnowledgeBaseConfig(
        "ragflow", "https://knowledge.fixture", "fixture-key", {},
    ))
    source = service.gateway.knowledge_sources()
    context = service.authenticate({"X-API-Key": user_key}, agent_id=identity["agent_id"])
    source.catalog(context)
    ctx = source.context(context)
    adapter = IndexedDocuments()
    monkeypatch.setattr(source.runtime, "_adapter", lambda: nullcontext(adapter))
    store = source.runtime._resource_store(ctx)
    private = KnowledgeBase(ctx.account_id, uuid4(), "发布资料", "private", ctx.user_id,
                            "external/ragflow", uuid4().hex, owner_user_generation=ctx.user_generation)
    shared = KnowledgeBase(ctx.account_id, uuid4(), "交接资料", "shared", None,
                           "external/ragflow", uuid4().hex)
    scope = DBTenantScope(ctx.account_id, scope_mode="system_worker")
    with tenant_scope(scope):
        store.catalog.add(private, {})
        store.catalog.add(shared, {ctx.user_id: KnowledgeBaseGrant("read", ctx.user_generation)})
    yield http, service, headers, identity, source, ctx, private, shared, store
    with tenant_scope(scope), store._transaction() as cursor:
        cursor.execute("DELETE FROM document_resource_bindings WHERE account_id=%s", (ctx.account_id,))
        cursor.execute("DELETE FROM knowledge_bases WHERE account_id=%s", (ctx.account_id,))


def test_library_selection_includes_documents_added_after_session_creation(knowledge, runtime):
    http, service, headers, identity, source, ctx, private, shared, _ = knowledge
    catalog = http.get("/api/v1/bot/knowledge-bases", headers=headers)
    assert catalog.status_code == 200, catalog.json
    assert {row["id"] for row in catalog.json["data"]["items"]} == {str(private.id), str(shared.id)}
    scope = Scope(memory_scope="authorized", memory_owners=[], knowledge_base_ids=[str(private.id)]).model_dump()
    saved = http.patch(f"/api/v1/bot/identities/{identity['binding_id']}",
        headers={**headers, "Idempotency-Key": "library-default"},
        json={"expected_revision": identity["revision"], "default_scope": scope})
    assert saved.status_code == 200, saved.json
    created = http.post("/api/v1/bot/sessions", headers={**headers, "Idempotency-Key": "library-session"},
                        json={"title": "整库动态取材", "binding_id": identity["binding_id"]})
    assert created.status_code == 201, created.json
    session = created.json["data"]
    assert session["scope"]["knowledge_base_ids"] == [str(private.id)]
    with source.runtime.open_documents(ctx, private.id, write=True) as documents:
        first = documents.ingest("release.md", "text/markdown", "发布负责人为林悦。".encode())
        second = documents.ingest("review.md", "text/markdown", "发布验收时间为周五10点。".encode())
    preview = http.post("/api/v1/bot/context-preview", headers=headers,
                        json={"session_id": session["session_id"], "input": {"text": "整理发布安排"}})
    assert preview.status_code == 200 and preview.json["data"]["ready"], preview.json
    assert preview.json["data"]["context"]["memory"]["selected_knowledge_base_count"] == 1
    submitted = http.post(f"/api/v1/bot/sessions/{session['session_id']}/tasks",
                          headers={**headers, "Idempotency-Key": "library-question"}, json={"text": "整理发布安排"})
    assert submitted.status_code == 202, submitted.json
    parent = complete_task(runtime, service, submitted.json["data"]["task_id"])
    retrievals = runtime.store.list(ctx.account_id, "bot_step", {"task_id": parent["task_id"], "kind": "retrieve"})
    sources = next(row["output"]["sources"] for row in retrievals if "sources" in (row.get("output") or {}))
    assert {row["uri"] for row in sources} == {first.uri, second.uri}
    assert {row["knowledge_base_id"] for row in sources} == {str(private.id)}
    assert parent["result"]["citations"]
    tool_result = service.gateway.tool(parent, "search_memory", {"query": "发布"}, session["scope"], [])
    assert {row["uri"] for row in tool_result["sources"]} == {first.uri, second.uri}
    document = service.gateway.tool(parent, "read_memory", {"uri": second.uri}, session["scope"], [])
    assert document["sources"][0]["text"] == "发布验收时间为周五10点。"


def test_shared_library_read_grant_uses_current_user_and_native_namespace(knowledge, runtime):
    _, service, _, _, source, ctx, _, shared, _ = knowledge
    publisher = source.context(runtime.ctx)
    with source.runtime.open_documents(publisher, shared.id, write=True) as documents:
        resource = documents.ingest("handover.pdf", "application/pdf", "交接检查要求双人复核。".encode())
    scope = Scope(memory_scope="authorized", memory_owners=[], knowledge_base_ids=[str(shared.id)]).model_dump()
    source.validate(ctx, scope)
    found = source.search(ctx, scope, "交接检查")
    assert [item["uri"] for item in found] == [resource.uri]
    assert found[0]["title"] == "handover.pdf"
    assert service.gateway.in_scope(found[0], ctx, scope)
    document = source.read(ctx, scope, resource.uri)
    assert document["text"] == "交接检查要求双人复核。"


def test_source_details_read_indexed_chunks_for_an_english_filename_and_chinese_content(knowledge, monkeypatch):
    http, _, headers, identity, source, ctx, private, _, _ = knowledge
    text = "内存占用超过72%并连续6分钟时暂停扩量，由许清复核。"
    with source.runtime.open_documents(ctx, private.id, write=True) as documents:
        resource = documents.ingest("release-audit-supplement.md", "text/markdown", text.encode())
        revision = documents.reference(resource.resource_id).object_id
    with source.runtime._adapter() as adapter:
        search = adapter.search
        monkeypatch.setattr(adapter, "search", lambda query, refs, **kwargs:
            [chunk for chunk in search(query, refs, **kwargs) if query in chunk.content])
    scope = Scope(memory_scope="authorized", memory_owners=[], knowledge_base_ids=[str(private.id)]).model_dump()
    created = http.post("/api/v1/bot/sessions", headers={**headers, "Idempotency-Key": "indexed-source-session"},
        json={"title": "资料原文读取", "binding_id": identity["binding_id"], "scope": scope})
    assert created.status_code == 201, created.json
    response = http.get("/api/v1/bot/memories", headers=headers,
        query_string={"uri": resource.uri, "context_session_id": created.json["data"]["session_id"]})
    assert response.status_code == 200, response.json
    item = response.json["data"]["items"][0]
    assert item["text"] == text
    assert item["title"] == "release-audit-supplement.md"
    assert {name: item[name] for name in ("can_correct", "can_forget")} == {
        "can_correct": False, "can_forget": False,
    }
    indexed = source.read(ctx, scope, resource.uri)
    assert indexed["chunk_ids"] == ["chunk-1"]
    assert indexed["document_revision"] == revision


def test_followup_relabels_history_citations_when_new_library_documents_rank_first(knowledge, runtime, monkeypatch):
    http, service, headers, identity, source, ctx, private, _, _ = knowledge
    with source.runtime.open_documents(ctx, private.id, write=True) as documents:
        release = documents.ingest("release.md", "text/markdown", "回调错误率超过0.18%持续3分钟时暂停扩量。".encode())
    scope = Scope(memory_scope="authorized", memory_owners=[], knowledge_base_ids=[str(private.id)]).model_dump()
    created = http.post("/api/v1/bot/sessions", headers={**headers, "Idempotency-Key": "followup-session"},
        json={"title": "新增资料连续问答", "binding_id": identity["binding_id"], "scope": scope})
    assert created.status_code == 201, created.json
    session_id = created.json["data"]["session_id"]

    def answer_from_source(messages, on_text_delta):
        materials = next(json.loads(message["content"].split("\n", 1)[1])
                         for message in messages if message["content"].startswith("以下是本轮可参考的资料与来源："))
        sources = materials["sources"]
        history = [message for message in messages if message["role"] == "assistant"]
        if history:
            previous = next(row for row in sources if row["uri"] == release.uri)
            assert history[-1]["content"] == f"{previous['text']}[{previous['citation_id']}]"
        current = sources[0]
        return [], f"{current['text']}[{current['citation_id']}]"

    runtime.llm.stream_hook = answer_from_source
    submitted = http.post(f"/api/v1/bot/sessions/{session_id}/tasks",
        headers={**headers, "Idempotency-Key": "followup-first"}, json={"text": "回调错误率门禁是什么？"})
    assert submitted.status_code == 202, submitted.json
    completed = complete_task(runtime, service, submitted.json["data"]["task_id"])
    assert completed["result"]["citations"][0]["uri"] == release.uri
    original_task_id, original_result = completed["task_id"], completed["result"]
    with source.runtime.open_documents(ctx, private.id, write=True) as documents:
        supplement = documents.ingest("latency.md", "text/markdown", "P99超过240毫秒持续4分钟时暂停扩量，由周然复核。".encode())
    with source.runtime._adapter() as adapter:
        search = adapter.search
        monkeypatch.setattr(adapter, "search", lambda *args, **kwargs: sorted(
            search(*args, **kwargs), key=lambda hit: hit.uri != supplement.uri))
    submitted = http.post(f"/api/v1/bot/sessions/{session_id}/tasks",
        headers={**headers, "Idempotency-Key": "followup-new-document"}, json={"text": "新加入的P99门禁是什么？"})
    assert submitted.status_code == 202, submitted.json
    completed = complete_task(runtime, service, submitted.json["data"]["task_id"])
    assert completed["result"]["citations"][0]["uri"] == supplement.uri
    assert "240毫秒持续4分钟" in completed["result"]["text"]
    persisted = http.get(f"/api/v1/bot/tasks/{original_task_id}", headers=headers)
    assert persisted.status_code == 200, persisted.json
    assert persisted.json["data"]["result"] == original_result


def test_read_tool_expands_a_search_hit_into_all_indexed_document_chunks(knowledge, runtime, monkeypatch):
    http, service, headers, identity, source, ctx, private, _, _ = knowledge
    paragraphs = ["审批流程分为准备、校验和确认。", "校验负责人为林悦。", "扩量前由郑航确认审批。"]
    with source.runtime.open_documents(ctx, private.id, write=True) as documents:
        resource = documents.ingest("approval.md", "text/markdown", "\n\n".join(paragraphs).encode())
    with source.runtime._adapter() as adapter:
        monkeypatch.setattr(adapter, "search_dataset", lambda *args, **kwargs: [
            ResourceChunk(resource.uri, "chunk-3", paragraphs[2], 1)
        ])
    scope = Scope(memory_scope="authorized", memory_owners=[], knowledge_base_ids=[str(private.id)]).model_dump()
    created = http.post("/api/v1/bot/sessions", headers={**headers, "Idempotency-Key": "expanded-session"},
        json={"title": "审批流程完整读取", "binding_id": identity["binding_id"], "scope": scope})
    assert created.status_code == 201, created.json
    runtime.llm.planned_calls.append({"tool": "read_memory", "input": {"uri": resource.uri}})
    submitted = http.post(f"/api/v1/bot/sessions/{created.json['data']['session_id']}/tasks",
        headers={**headers, "Idempotency-Key": "expanded-message"}, json={"text": "读取完整审批流程"})
    assert submitted.status_code == 202, submitted.json
    complete_task(runtime, service, submitted.json["data"]["task_id"])
    reply = next(json.loads(message["content"]) for message in runtime.llm.messages[-1] if message["role"] == "tool")
    assert reply["sources"][0]["text"] == "\n\n".join(paragraphs)


def test_library_selection_satisfies_a_published_template_document_requirement(knowledge, runtime):
    http, service, headers, identity, source, ctx, private, _, _ = knowledge
    with source.runtime.open_documents(ctx, private.id, write=True) as documents:
        resource = documents.ingest("release.md", "text/markdown", "发布前由林悦核对回滚步骤。".encode())
    declaration = TemplateRegistry().get("weekly_report")
    declaration.update(id="kb_release", name="发布资料核对", tools=["read_memory"],
        permission_requirements=[{"action": "resource.read", "scope": resource.uri},
                                 {"action": "file.write", "scope": "user"}])
    publisher = service.authenticate({"X-API-Key": headers["X-API-Key"]}, agent_id=identity["agent_id"])
    service.memory.add_managed_skill(publisher, "---\n" + yaml.safe_dump({"name": "kb-release",
        "description": "核对发布资料", "memorybot_template": declaration}, allow_unicode=True)
        + "---\n依据发布资料核对步骤。")
    scope = Scope(memory_scope="authorized", memory_owners=[], knowledge_base_ids=[str(private.id)]).model_dump()
    created = http.post("/api/v1/bot/sessions", headers={**headers, "Idempotency-Key": "template-kb-session"},
        json={"title": "整库授权模板取材", "binding_id": identity["binding_id"], "scope": scope})
    assert created.status_code == 201, created.json
    session_id = created.json["data"]["session_id"]
    message = {"text": "核对发布步骤", "template_id": "kb_release"}
    preview = http.post("/api/v1/bot/context-preview", headers=headers,
                        json={"session_id": session_id, "input": message})
    assert preview.status_code == 200 and preview.json["data"]["ready"], preview.json
    submitted = http.post(f"/api/v1/bot/sessions/{session_id}/tasks",
        headers={**headers, "Idempotency-Key": "template-kb-message"}, json=message)
    assert submitted.status_code == 202, submitted.json
    completed = complete_task(runtime, service, submitted.json["data"]["task_id"])
    assert [citation["uri"] for citation in completed["result"]["citations"]] == [resource.uri]
    assert completed["result"]["file_ids"]
    followup = http.post("/api/v1/bot/sessions", headers={**headers, "Idempotency-Key": "artifact-session"},
        json={"title": "本条成果独立取材", "binding_id": identity["binding_id"],
              "scope": Scope(memory_scope="authorized", memory_owners=[]).model_dump()})
    assert followup.status_code == 201, followup.json
    body = {"text": "继续整理这份成果", "file_ids": completed["result"]["file_ids"]}
    session_id = followup.json["data"]["session_id"]
    preview = http.post("/api/v1/bot/context-preview", headers=headers,
                        json={"session_id": session_id, "input": body})
    assert preview.status_code == 200 and preview.json["data"]["ready"], preview.json
    submitted = http.post(f"/api/v1/bot/sessions/{session_id}/tasks",
        headers={**headers, "Idempotency-Key": "artifact-message"}, json=body)
    assert submitted.status_code == 202, submitted.json
    revised = complete_task(runtime, service, submitted.json["data"]["task_id"])
    assert [citation["uri"] for citation in revised["result"]["citations"]] == [resource.uri]
    assert revised["result"]["file_ids"]


@pytest.mark.parametrize("lookup", ["catalog", "reference-list"])
def test_search_artifact_keeps_the_matched_revision(knowledge, runtime, monkeypatch, lookup):
    client, service, headers, identity, source, ctx, private, _, _ = knowledge
    if lookup == "reference-list":
        monkeypatch.setattr(RagFlowDocumentBackend, "search_catalog", None)
    old_text = "发布前由林悦审批，灰度观察十五分钟。"
    new_text = "发布前由许清审批，灰度观察三十分钟。"
    with source.runtime.open_documents(ctx, private.id, write=True) as documents:
        resource = documents.ingest("before.md", "text/markdown", old_text.encode())
        old_reference = documents.reference(resource.resource_id)
    with source.runtime._adapter() as adapter:
        original_search = adapter.search
    swapped = []

    def search_then_replace(query, refs, *, limit):
        hits = original_search(query, refs, limit=limit)
        if not swapped:
            with source.runtime.open_documents(ctx, private.id, write=True) as documents:
                documents.replace(
                    resource.resource_id, "after.md", "text/markdown", new_text.encode()
                )
                swapped.append(documents.reference(resource.resource_id))
        return hits

    monkeypatch.setattr(adapter, "search", search_then_replace)
    captured = []
    original = source.search

    def capture(*args, **kwargs):
        hits = original(*args, **kwargs)
        captured.append(hits)
        return hits

    monkeypatch.setattr(source, "search", capture)
    scope = Scope(
        memory_scope="authorized", memory_owners=[], knowledge_base_ids=[str(private.id)]
    ).model_dump()
    session = client.post(
        "/api/v1/bot/sessions",
        headers={**headers, "Idempotency-Key": "search-revision-session"},
        json={"title": "搜索版本一致性", "binding_id": identity["binding_id"], "scope": scope},
    )
    assert session.status_code == 201, session.json
    path = f"/api/v1/bot/sessions/{session.json['data']['session_id']}/tasks"
    body = {"text": "依据发布资料整理复核清单", "template_id": "weekly_report"}
    accepted = client.post(
        path, headers={**headers, "Idempotency-Key": "search-revision-message"}, json=body
    )
    assert accepted.status_code == 202, accepted.json
    completed = complete_task(runtime, service, accepted.json["data"]["task_id"])
    artifact = service.store.get(
        ctx.account_id,
        "bot_file",
        {"file_id": completed["result"]["file_ids"][0]},
        user_id=ctx.user_id,
    )
    assert captured[0][0]["text"] == old_text
    assert captured[0][0]["title"] == "before.md"
    assert captured[0][0]["document_revision"] == old_reference.object_id
    assert artifact["metadata"]["memory_sources"][0]["document_revision"] == old_reference.object_id
    followup = client.post(
        path,
        headers={**headers, "Idempotency-Key": "search-revision-followup"},
        json={"text": "依据更新后的资料重新整理发布清单"},
    )
    assert followup.status_code == 202, followup.json
    complete_task(runtime, service, followup.json["data"]["task_id"])
    assert captured[-1][0]["text"] == new_text
    assert captured[-1][0]["title"] == "after.md"
    assert captured[-1][0]["document_revision"] == swapped[0].object_id
