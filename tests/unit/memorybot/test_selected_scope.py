from types import SimpleNamespace

import pytest

from core.models import RequestContext
from memorybot.agfs_gateway import AGFSMemoryGateway
from memorybot.gateway import MemoryGateway
from memorybot.models import Scope, public
from memorybot.read_scope import authorize_read, authorize_write, memory_owners, write_context
from memorybot.service import BotService
from memorybot.templates import TemplateRegistry


def context():
    return RequestContext(
        "tenant", "alice", "bot", "session", "trace",
        visible_owner_spaces=("user:alice", "agent:bot", "agent:delivery"),
    )


@pytest.mark.parametrize("selected", [["user:alice", "agent:bot"], ["agent:delivery"], []])
def test_public_scope_preserves_selected_owner_snapshot(selected):
    scope = Scope(memory_scope="authorized", memory_owners=selected).model_dump()
    assert public("session", {"scope": scope})["scope"]["memory_owners"] == sorted(selected)
    assert memory_owners(context(), scope) == sorted(selected)


def test_owner_spaces_normalize_and_deduplicate():
    assert Scope(memory_owners=["agent_delivery", "agent:delivery", "user_alice"]).memory_owners == [
        "agent:delivery", "user:alice",
    ]


@pytest.mark.parametrize("selected", [["user:alice", "agent:bot"], ["agent:delivery"], []])
def test_sql_directory_roots_use_selected_owner_set(selected):
    ctx = context()
    scope = {"memory_scope": "authorized", "memory_owners": selected}
    directories = {
        "user:alice": "ctx://tenant/users/alice/memories/entities",
        "agent:bot": "ctx://tenant/agents/bot/memories/cases",
        "agent:delivery": "ctx://tenant/agents/delivery/memories/cases",
    }
    fs = SimpleNamespace(
        count_memory_children=lambda request: {
            directories[owner]: 1 for owner in request.visible_owner_spaces
        }
    )
    actual, owners = MemoryGateway._memory_directories(fs, ctx, scope)
    assert set(actual) == {directories[owner] for owner in selected}
    assert owners == sorted(selected)


@pytest.mark.parametrize("selected", [["user:alice", "agent:bot"], ["agent:delivery"], []])
def test_agfs_directory_roots_use_selected_owner_set(selected):
    gateway = object.__new__(AGFSMemoryGateway)
    gateway.fs = SimpleNamespace(
        list_children_including_inactive=lambda root, request: [root + "/cases"],
        list_children=lambda directory, request: [directory + "/release"],
    )
    scope = {"memory_scope": "authorized", "memory_owners": selected}
    assert set(gateway._listed_memories(context(), scope)) == {
        f"ctx://tenant/{kind}s/{owner}/memories/cases/release"
        for kind, owner in (value.split(":", 1) for value in selected)
    }


def test_template_intersects_selected_memory_sources():
    template = {
        "permission_requirements": [{"action": "memory.read", "scope": "authorized"}],
        "tools": ["search_memory"],
    }
    scope = {"memory_scope": "authorized", "memory_owners": ["agent:delivery"]}
    assert TemplateRegistry.execution_scope(template, context(), scope)["memory_owners"] == [
        "agent:delivery"
    ]


def test_empty_memory_selection_keeps_template_message_inputs_ready():
    template = TemplateRegistry().get("weekly_report")
    scope = {"memory_scope": "authorized", "memory_owners": [], "resource_ids": []}
    assert TemplateRegistry.authorize(template, context(), scope) == template
    assert TemplateRegistry.execution_scope(template, context(), scope)["memory_owners"] == []


def test_selected_agent_uri_and_independent_selected_resource_are_readable():
    ctx = context()
    resource = "ctx://tenant/users/alice/memories/documents/guide"
    scope = {
        "memory_scope": "authorized", "memory_owners": ["agent:delivery"],
        "resource_ids": [resource],
    }
    authorize_read(ctx, scope, "ctx://tenant/agents/delivery/memories/cases/release")
    authorize_read(ctx, scope, resource, context_type="RESOURCE", owner_space="user:alice")
    assert MemoryGateway.in_scope(
        {"uri": resource, "context_type": "RESOURCE", "owner_space": "user:alice"}, ctx, scope
    )


def test_template_resource_uri_matches_selected_content_uri():
    uri = "ctx://tenant/users/alice/memories/documents/guide"
    template = {"permission_requirements": [{"action": "resource.read", "scope": uri}]}
    scope = {"memory_owners": [], "resource_ids": [uri + "/content.md"]}
    effective = TemplateRegistry.execution_scope(template, context(), scope)
    assert effective["resource_uris"] == [uri]
    authorize_read(context(), effective, uri, context_type="RESOURCE")


def test_bound_capture_uses_native_user_and_dedicated_agent_write_targets():
    ctx = context()
    actual = write_context(ctx, binding_id="binding")
    assert actual.visible_owner_spaces == ("agent:bot", "user:alice")
    assert actual.agent_id == "bot"
    for uri in (
        "ctx://tenant/users/alice/memories/entities/release",
        "ctx://tenant/agents/bot/memories/cases/release",
    ):
        authorize_write(actual, uri, binding_id="binding")


def test_message_can_read_all_chunks_of_selected_document():
    uris = [f"ctx://tenant/users/alice/memories/documents/guide-{index}" for index in range(101)]
    reads = []
    service = object.__new__(BotService)
    service.gateway = SimpleNamespace(read_memory=lambda ctx, uri, scope: reads.append(uri))
    scope = {"memory_scope": "authorized", "memory_owners": [], "resource_ids": []}
    files = [{"metadata": {"memory_sources": [{"uri": uri} for uri in uris]}}]
    effective = service.input_scope(context(), scope, files)
    assert effective["resource_ids"] == uris
    assert set(reads) == set(uris)
    assert scope["resource_ids"] == []


def test_selected_search_passes_exact_owner_filter_to_backend():
    ctx = context()
    captured = []
    gateway = object.__new__(MemoryGateway)

    def search(query, request, **options):
        captured.append((request.visible_owner_spaces, request.agent_id, options))
        return SimpleNamespace(hits=[SimpleNamespace(
            uri="ctx://tenant/agents/delivery/memories/cases/release"
        )])

    gateway.service = SimpleNamespace(get_read_api=lambda: SimpleNamespace(search_memory=search))
    gateway.read_memory = lambda request, uri, scope=None: {
        "uri": uri, "context_type": "MEMORY", "owner_space": "agent:delivery"
    }
    rows = gateway.list_memories(
        ctx, "发布", {"memory_scope": "authorized", "memory_owners": ["agent:delivery"]}
    )
    assert [row["owner_space"] for row in rows] == ["agent:delivery"]
    assert captured == [
        (
            ("agent:delivery",), "",
            {"top_k": 30, "context_type": "MEMORY", "_include_message_evidence": False},
        )
    ]
