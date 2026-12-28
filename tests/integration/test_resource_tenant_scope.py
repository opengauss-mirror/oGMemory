"""Normal resource ownership and shared grants through an isolated SQL runtime role."""

import os
from dataclasses import replace
from uuid import uuid4

import pytest

from core.document_backend import DocumentRef
from core.knowledge_base import KnowledgeBase, KnowledgeBaseGrant
from core.resource_models import DocumentResource
from core.tenant_scope import DBTenantScope, tenant_scope
from fs.sql_adapter.pool import SharedConnectionPool
from server.document_resource_store import SQLDocumentResourceStore

pytestmark = pytest.mark.integration


@pytest.fixture
def resource_store():
    runtime_dsn = os.environ.get("TEST_RESOURCE_RUNTIME_DSN")
    schema_dsn = os.environ.get("TEST_RESOURCE_SCHEMA_DSN")
    if not runtime_dsn or not schema_dsn:
        pytest.skip("TEST_RESOURCE_RUNTIME_DSN and TEST_RESOURCE_SCHEMA_DSN select isolated SQL roles")
    from psycopg2.extensions import parse_dsn

    pool = SharedConnectionPool(
        runtime_dsn, pool_size=1,
        dialect=os.environ.get("TEST_RESOURCE_SQL_DIALECT", "postgresql"),
        schema_connection_string=schema_dsn,
        enforce_db_isolation=True,
        schema_grant_roles=(parse_dsn(runtime_dsn)["user"],),
    )
    store = SQLDocumentResourceStore(pool)
    account = "resource-" + uuid4().hex
    yield store, account
    with tenant_scope(DBTenantScope(account, scope_mode="system_worker", worker_mode="tenant_purge")), store._transaction() as cur:
        cur.execute("DELETE FROM document_resource_pending_uploads WHERE account_id=%s", (account,))
        cur.execute("DELETE FROM document_resource_bindings WHERE account_id=%s", (account,))
        cur.execute("DELETE FROM knowledge_bases WHERE account_id=%s", (account,))
    pool.close_all()


def test_private_owner_and_shared_writer_document_lifecycle(resource_store):
    store, account = resource_store
    generation = "2026-11-30T00:00:00+00:00"
    owner = DBTenantScope(account, user_id="alice", user_generation=generation)
    writer = DBTenantScope(account, user_id="bob", user_generation=generation)
    administrator = DBTenantScope(account, scope_mode="tenant_admin")
    private = KnowledgeBase(account, uuid4(), "Owner library", "private", "alice", "external/ragflow",
                            uuid4().hex, owner_user_generation=generation)
    with tenant_scope(owner):
        store.catalog.add(private, {})
        resource = DocumentResource(account, uuid4(), "guide.md", "text/markdown")
        ref = DocumentRef(resource, private.backend, private.namespace, uuid4().hex)
        store.add(ref)
        assert store.catalog.get(account, private.id)[0] == private
        assert store.get(account, resource.resource_id).ref == ref
        assert store.list_active(account, private.backend, private.namespace) == [ref]
        updated = replace(ref, object_id=uuid4().hex)
        assert store.replace(store.get(account, resource.resource_id), updated)
        store.clear_retired(store.get(account, resource.resource_id))
        binding = store.get(account, resource.resource_id)
        assert store.mark_deleted(binding)
        store.remove(binding)
        store.catalog.remove(private)

    shared = KnowledgeBase(account, uuid4(), "Shared library", "shared", None,
                           "external/ragflow", uuid4().hex)
    with tenant_scope(administrator):
        store.catalog.add(shared, {"bob": KnowledgeBaseGrant("write", generation)})
    with tenant_scope(writer):
        stored, grants = store.catalog.get(account, shared.id)
        assert stored == shared and grants["bob"].permission == "write"
        resource = DocumentResource(account, uuid4(), "team.md", "text/markdown")
        ref = DocumentRef(resource, shared.backend, shared.namespace, uuid4().hex)
        store.add(ref)
        assert store.list_page(account, shared.backend, shared.namespace, limit=10, offset=0) == ([resource], 1)
        binding = store.get(account, resource.resource_id)
        assert store.mark_deleted(binding)
        store.remove(binding)
    with tenant_scope(administrator):
        store.catalog.remove(shared)


def test_runtime_shared_grants_with_single_connection_pool(resource_store):
    from core.knowledge_base import KnowledgeBaseContext
    from core.models import Role
    from providers.unified_config import (
        ExternalKnowledgeBaseConfig,
        KnowledgeBaseConfig,
        OgMemConfig,
    )
    from server.api_keys import APIKeyManager
    from server.document_resource_runtime import DocumentResourceRuntime
    from server.sql_control_plane_store import SQLControlPlaneStore

    store, account = resource_store
    control = SQLControlPlaneStore(pool=store._pool, control_plane_only=True)
    keys = APIKeyManager(control)
    keys.create_account(account, "alice")
    keys.register_user(account, "bob")
    config = OgMemConfig(knowledge_base=KnowledgeBaseConfig(mode="external", external=ExternalKnowledgeBaseConfig(
        "ragflow", "https://scope.fixture", "fixture-key", {},
    )))
    runtime = DocumentResourceRuntime(config, store._pool, control)
    base = KnowledgeBase(account, uuid4(), "Team library", "shared", None, "external/ragflow", uuid4().hex)
    with tenant_scope(DBTenantScope(account, scope_mode="tenant_admin")):
        store.catalog.add(base, {})
    ctx = KnowledgeBaseContext(account, "alice", "", "", str(uuid4()), role=Role.ADMIN,
                               user_generation=keys.get_users(account)[0]["created_at"])
    assert runtime.put_knowledge_base_member(ctx, base.id, "bob", {"permission": "write"}) == {
        "user_id": "bob", "permission": "write",
    }
    assert runtime.list_knowledge_base_members(ctx, base.id, "")["members"] == [
        {"user_id": "bob", "permission": "write"},
    ]
