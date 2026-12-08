from unittest.mock import MagicMock

from core.models import RequestContext
from core.tenant_scope import DBTenantScope, current_tenant_scope, tenant_scope
from fs.sql_adapter.opengauss_dialect import OpenGaussDialect
from fs.sql_adapter.pool import PoolAdapterMixin
from fs.sql_adapter.tenant_rls import owner_policy_sql


def test_authenticated_scope_keeps_visible_owners_and_resource_namespace():
    ctx = RequestContext("acme", "用户,alice@example.com", "ops", "session", "trace",
                         visible_owner_spaces=("user:用户,alice@example.com", "agent:ops", "space:team"))
    scope = DBTenantScope.from_context(ctx, user_generation="2026-11-30T00:00:00Z")
    assert scope.owner_spaces == ("user:用户,alice@example.com", "agent:ops", "space:team", "resource:acme")
    assert dict(scope.settings())["app.owner_spaces"] == (
        '{"user:用户,alice@example.com","agent:ops","space:team","resource:acme"}')
    assert scope.user_generation == "2026-11-30T00:00:00Z"


def test_request_scope_is_bound_as_transaction_local_settings():
    scope = DBTenantScope("acme", owner_spaces=("user:alice", "agent:ops"), user_id="alice", agent_id="ops")
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    with tenant_scope(scope):
        assert current_tenant_scope() == scope
        PoolAdapterMixin.bind_tenant(connection, "acme")
    assert current_tenant_scope() is None
    setting_count = len(scope.settings())
    assert ("app.agent_id", "ops") in scope.settings()
    assert cursor.execute.call_args_list[:setting_count] == [
        ((f"SET LOCAL {name} = %s", (value,)),) for name, value in scope.settings()
    ]
    assert cursor.execute.call_args_list[setting_count].args[0] == "SELECT pg_advisory_xact_lock_shared(%s)"


def test_opengauss_owner_policy_uses_the_same_write_predicate():
    prepared = OpenGaussDialect().prepare_schema(owner_policy_sql("memory_rows"))
    assert "memory_rows_tenant_write_guard" in prepared
    assert prepared.count("owner_space = ANY(") == 2
    assert prepared.count("current_setting('app.scope_mode') IN ('tenant_admin', 'system_worker')") == 2
    assert "COALESCE(NULLIF(current_setting('app.owner_spaces'), ''), '{}')::text[]" in prepared
