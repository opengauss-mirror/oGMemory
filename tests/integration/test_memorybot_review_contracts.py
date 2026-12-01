import pytest

from memorybot.models import Scope, new_id
from tests.integration.test_memorybot_identity_http import identity_http as identity_http
from tests.integration.test_memorybot_identity_http import register
from tests.integration.test_memorybot_knowledge_bases import knowledge as knowledge
from tests.integration.test_memorybot_runtime import runtime as runtime


@pytest.mark.parametrize("operation", ["create", "update"])
def test_legacy_session_schedule_keeps_its_agent(identity_http, runtime, operation):
    client, service, headers, key = identity_http
    binding = register(client, headers)
    admin = service.authenticate({"X-API-Key": headers["X-API-Key"]})
    service.memory.get_tenant_admin_service().create_agent(
        admin, runtime.ctx.account_id, "legacy", owner_user_id="viewer"
    )
    ctx = service.authenticate({"X-API-Key": key}, agent_id="legacy")
    with service.store.transaction(ctx.account_id, ctx.user_id) as tx:
        session = tx.insert(
            "bot_session",
            {
                "session_id": new_id("legacy"),
                "title": "历史会话",
                "agent_id": "legacy",
                "scope": Scope().model_dump(exclude_none=True),
            },
        )
    body = {
        "session_id": session["session_id"],
        "name": "历史会话复核",
        "task_input": {"text": "整理交接事项"},
        "timezone": "UTC",
        "rule": {"type": "once", "at": "2030-01-01T00:00:00Z"},
    }
    path = "/api/v1/bot/schedules?binding_id=" + binding["binding_id"]
    response = client.post(path, headers={**headers, "Idempotency-Key": "legacy-plan"}, json=body)
    assert response.status_code == 201
    if operation == "update":
        patch = {
            "expected_revision": response.json["data"]["revision"],
            "action": "update",
            "task_input": {"text": "复核并整理交接事项"},
        }
        path = (
            "/api/v1/bot/schedules/"
            + response.json["data"]["schedule_id"]
            + "?binding_id="
            + binding["binding_id"]
        )
        response = client.patch(
            path, headers={**headers, "Idempotency-Key": "legacy-plan-update"}, json=patch
        )
        assert response.status_code == 200
    row = service.store.get(
        ctx.account_id,
        "bot_schedule",
        {"schedule_id": response.json["data"]["schedule_id"]},
        user_id=ctx.user_id,
    )
    task = {**row, "task_id": "background-probe"}
    resolved = service.resolve_task_context(task)
    assert resolved.agent_id == "legacy"
    assert row["accepted_authz"].get("binding_id") is None


def test_document_read_keeps_actual_revision(knowledge, monkeypatch):
    client, service, headers, identity, source, ctx, private, _, _ = knowledge
    with source.runtime.open_documents(ctx, private.id, write=True) as documents:
        resource = documents.ingest("before.md", "text/markdown", b"old release procedure")
    scope = Scope(
        memory_scope="authorized", memory_owners=[], knowledge_base_ids=[str(private.id)]
    ).model_dump()
    created = client.post(
        "/api/v1/bot/sessions",
        headers={**headers, "Idempotency-Key": "revision-session"},
        json={"title": "版本一致性", "binding_id": identity["binding_id"], "scope": scope},
    )
    from server.document_resource_service import DocumentResourceService

    with source.runtime._adapter() as adapter:
        monkeypatch.setattr(
            adapter,
            "delete",
            lambda ref: int(adapter.documents.pop(ref.document_id, None) is not None),
            raising=False,
        )
    read = DocumentResourceService.read_chunks
    actual = {}

    def replace_then_read(documents, identifier, **kwargs):
        revised, _ = documents.replace(
            identifier, "after.md", "text/markdown", b"new release procedure"
        )
        ref, chunks = read(documents, revised.resource_id, **kwargs)
        actual["revision"], actual["title"] = ref.object_id, ref.resource.filename
        return ref, chunks

    monkeypatch.setattr(DocumentResourceService, "read_chunks", replace_then_read)
    source_read = source.read

    def capture(*args, **kwargs):
        result = source_read(*args, **kwargs)
        actual["returned_revision"] = result["document_revision"]
        return result

    monkeypatch.setattr(source, "read", capture)
    path = "/api/v1/bot/memories"
    query = {"uri": resource.uri, "context_session_id": created.json["data"]["session_id"]}
    response = client.get(path, headers=headers, query_string=query)
    assert response.status_code == 200
    item = response.json["data"]["items"][0]
    assert actual["returned_revision"] == actual["revision"]
    assert item["title"] == actual["title"]
    assert item["text"] == "new release procedure"
