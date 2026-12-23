from unittest.mock import MagicMock

import pytest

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


def test_standalone_owner_policies_match_runtime_generator():
    from fs.sql_adapter.tenant_rls import generated_schemas

    for path, ddl in generated_schemas():
        assert path.read_text(encoding="utf-8") == ddl, "Run python -m fs.sql_adapter.tenant_rls"
    assert "WHEN left(owner_space" not in owner_policy_sql("context_nodes")
    assert "WHEN left(owner_space" in owner_policy_sql("vectors", legacy_owner_aliases=True)


def test_archive_read_and_write_share_predicate_and_keep_evidence_read_only():
    from fs.sql_adapter.tenant_rls import ARCHIVE_PREDICATE, generated_schemas

    ddl = next(ddl for path, ddl in generated_schemas() if path.name == "db_schema.sql")
    policy = ddl.split("CREATE POLICY tenant_isolation ON session_archives", 1)[1].split(";", 1)[0]
    assert f"USING ({ARCHIVE_PREDICATE})" in policy
    assert f"WITH CHECK ({ARCHIVE_PREDICATE})" in policy
    evidence = ddl.split("CREATE POLICY archive_evidence ON session_archives FOR SELECT", 1)[1].split(";", 1)[0]
    assert "app.worker_mode" in evidence and "WITH CHECK" not in evidence
    prepared = OpenGaussDialect().prepare_schema(ddl)
    assert "session_archives_tenant_write_guard" in prepared
    assert "CREATE POLICY archive_evidence ON session_archives FOR SELECT" in prepared


def test_tool_artifact_policy_and_opengauss_write_guard_share_owner_checks():
    from fs.sql_adapter.tenant_rls import TOOL_RESULT_PREDICATE, generated_schemas

    ddl = next(ddl for path, ddl in generated_schemas() if path.name == "db_schema.sql")
    policy = "CREATE POLICY tenant_isolation ON tool_result_artifacts"
    statement = policy + ddl.split(policy, 1)[1].split(";", 1)[0] + ";"
    predicate = " ".join(TOOL_RESULT_PREDICATE.split())
    assert " ".join(statement.split()).count(predicate) == 2
    prepared = " ".join(OpenGaussDialect().prepare_schema(statement).split())
    assert "tool_result_artifacts_tenant_write_guard" in prepared
    assert prepared.count(predicate.replace(", true)", ")")) == 2


def test_all_symmetric_standalone_policies_are_generated():
    import re
    from fs.sql_adapter.tenant_rls import _STATIC_POLICIES, generated_schemas

    for path, ddl in generated_schemas():
        policies = set(re.findall(r"CREATE POLICY (\w+) ON (\w+)", ddl))
        policies.discard(("tenant_isolation", "trace_session_events"))  # trigger checks the parent
        policies.discard(("archive_evidence", "session_archives"))  # read only
        policies.discard(("tenant_isolation", "edge_projection_jobs"))  # different write rule
        assert policies == {(name, table) for table, (name, _) in _STATIC_POLICIES[path.name].items()}


def test_generated_policy_replaces_complete_statement_inside_do():
    from fs.sql_adapter.tenant_rls import _render_policies

    ddl = """-- CREATE POLICY tenant ON demo USING (false);
DO $install$ BEGIN
    EXECUTE 'CREATE POLICY tenant ON demo USING (false);';
    CREATE POLICY tenant ON demo
        USING (note = 'x;y' /* ; */)
        WITH CHECK (note = $literal$a;b$literal$);
EXCEPTION WHEN duplicate_object THEN NULL;
END $install$;
"""
    assert _render_policies(ddl, {"demo": ("tenant", "allowed")}) == """-- CREATE POLICY tenant ON demo USING (false);
DO $install$ BEGIN
    EXECUTE 'CREATE POLICY tenant ON demo USING (false);';
    CREATE POLICY tenant ON demo
        USING (allowed)
        WITH CHECK (allowed);
EXCEPTION WHEN duplicate_object THEN NULL;
END $install$;
"""


@pytest.mark.parametrize(("table", "policy", "kind", "invalid"), [
    ("demoé", "tenant", "table", "demoé"),
    ("demo", "tenant$extra", "policy", "tenant$extra"),
])
def test_policy_generation_and_rewriting_share_identifier_validation(table, policy, kind, invalid):
    from fs.sql_adapter.schema import match_create_policy
    from fs.sql_adapter.tenant_rls import policy_sql

    with pytest.raises(ValueError) as generation:
        policy_sql(table, "true", policy=policy)
    with pytest.raises(ValueError) as rewriting:
        match_create_policy(f"CREATE POLICY {policy} ON {table} USING (true);")
    assert str(generation.value) == str(rewriting.value) == f"Unsupported CREATE POLICY {kind} name {invalid!r}"
