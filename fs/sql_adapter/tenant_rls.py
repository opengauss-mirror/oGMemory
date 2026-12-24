"""Canonical tenant and owner policy SQL for SQL storage adapters."""

from __future__ import annotations

import re
from textwrap import indent

TENANT_PREDICATE = "account_id = current_setting('app.account_id', true)"
_OWNER_PREDICATE = """account_id = current_setting('app.account_id', true)
        AND (
            current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (COALESCE(length(owner_space), 0) > 0 AND {owner} = ANY(
                COALESCE(NULLIF(current_setting('app.owner_spaces', true), ''), '{{}}')::text[]))
        )"""
OWNER_PREDICATE = _OWNER_PREDICATE.format(owner="owner_space")
ARCHIVE_PREDICATE = """account_id = current_setting('app.account_id', true)
        AND (current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (coalesce(length(owner_user_id), 0) > 0 AND owner_user_id = current_setting('app.user_id', true)
                AND (coalesce(owner_agent_id = current_setting('app.agent_id', true), false) OR (
                    coalesce(length(owner_agent_id), 0) = 0
                    AND coalesce(length(current_setting('app.agent_id', true)), 0) = 0))))"""
TOOL_RESULT_PREDICATE = """account_id = current_setting('app.account_id', true)
        AND (
            current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (coalesce(length(owner_user_id), 0) > 0
                AND COALESCE(owner_agent_id = ogmemory_tool_result_agent_key(current_setting('app.agent_id', true)), false)
                AND ('user:' || owner_user_id) = ANY(
                COALESCE(NULLIF(current_setting('app.owner_spaces', true), ''), '{}')::text[]))
        )"""
OUTBOX_PREDICATE = """account_id = current_setting('app.account_id', true)
        OR (current_user = 'ogmem_worker' AND current_setting('app.worker_mode', true) = 'outbox_claim')"""
FEEDBACK_PREDICATE = """account_id = current_setting('app.account_id', true) AND (
        current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
        OR owner_space = 'user:' || current_setting('app.user_id', true))"""
GRAPH_EDGE_PREDICATE = """account_id = current_setting('app.account_id', true)
        AND graph_edge_endpoints_visible(account_id, source_id, target_id)"""
_CANONICAL_OWNER = """CASE
    WHEN left(owner_space, 5) = 'user_' THEN 'user:' || substr(owner_space, 6)
    WHEN left(owner_space, 6) = 'agent_' THEN 'agent:' || substr(owner_space, 7)
    ELSE owner_space END"""


def _create_policy(table: str, policy: str, predicate: str) -> str:
    return f"""CREATE POLICY {policy} ON {table}
    USING ({predicate})
    WITH CHECK ({predicate});"""


# The rewriting paths construct unquoted SQL identifiers from these names.
_POLICY_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")


def validate_policy_identifier(name: str, kind: str) -> None:
    """Validate a complete unquoted name before interpolating policy SQL."""
    if not _POLICY_IDENTIFIER.fullmatch(name):
        raise ValueError(f"Unsupported CREATE POLICY {kind} name {name!r}")


def policy_sql(table: str, predicate: str, *, policy: str = "tenant_isolation") -> str:
    validate_policy_identifier(table, "table")
    validate_policy_identifier(policy, "policy")
    return f"""
ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS {policy} ON {table};
{_create_policy(table, policy, predicate)}
"""


def owner_policy_sql(table: str, *, policy: str = "tenant_isolation", legacy_owner_aliases: bool = False) -> str:
    predicate = _OWNER_PREDICATE.format(owner=_CANONICAL_OWNER) if legacy_owner_aliases else OWNER_PREDICATE
    return policy_sql(table, predicate, policy=policy)


def tenant_policy_sql(table: str, *, policy: str = "tenant_isolation") -> str:
    return policy_sql(table, TENANT_PREDICATE, policy=policy)


# Regenerate the standalone DDL with python -m fs.sql_adapter.tenant_rls.
_STATIC_POLICIES = {
    "db_schema.sql": {
        **{name: ("tenant_isolation", TENANT_PREDICATE) for name in (
            "relation_edges", "skill_candidates", "skill_candidate_evidence", "skill_example_evidence",
            "billing_credit_events", "billing_trace_ids", "billing_trace_totals", "billing_usage_rollups",
            "billing_storage_snapshots", "billing_credit_ledger", "code_workspace_sync_roots",
            "feedback_clock", "feedback_utility_history",
        )},
        "tool_result_artifacts": ("tenant_isolation", TOOL_RESULT_PREDICATE),
        "outbox_events": ("tenant_isolation", OUTBOX_PREDICATE),
        "feedback_sessions": ("tenant_isolation", FEEDBACK_PREDICATE),
        "feedback_log": ("tenant_isolation", FEEDBACK_PREDICATE),
        "feedback_dependencies": ("tenant_isolation", FEEDBACK_PREDICATE),
        "feedback_revocations": ("tenant_isolation", FEEDBACK_PREDICATE),
        "context_nodes": ("tenant_isolation", OWNER_PREDICATE),
        "session_archives": ("tenant_isolation", ARCHIVE_PREDICATE),
        "dream_recalls": ("dream_recalls_tenant", OWNER_PREDICATE),
        "trace_events": ("tenant_isolation", OWNER_PREDICATE),
        "trace_sessions": ("tenant_isolation", OWNER_PREDICATE),
    },
    "graph_schema.sql": {
        "graph_nodes": ("tenant_isolation", OWNER_PREDICATE),
        "graph_edges": ("tenant_isolation", GRAPH_EDGE_PREDICATE),
    },
}


def _render_policies(ddl, policies):
    from fs.sql_adapter.schema import match_create_policy, postgres_static_statements, replace_sql_spans

    edits = []
    found = set()
    for offset, code, _ in postgres_static_statements(ddl, True):
        match = match_create_policy(ddl[offset:offset + len(code)])
        if match is None:
            continue
        policy, table = match.policy, match.table
        expected = policies.get(table)
        if expected is None or policy != expected[0]:
            continue
        end = offset + len(code)
        if table in found or ddl[end:end + 1] != ";":
            raise ValueError(f"Expected one complete {policy} policy on {table}")
        found.add(table)
        start = offset + match.start
        line_prefix = ddl[ddl.rfind("\n", 0, start) + 1:start]
        padding = line_prefix if not line_prefix.strip() else ""
        statement = _create_policy(table, policy, expected[1])
        edits.append((start, end + 1, indent(statement, padding).removeprefix(padding)))

    for table in policies.keys() - found:
        raise ValueError(f"Expected one {policies[table][0]} policy on {table}")

    return replace_sql_spans(ddl, edits)


def generated_schemas():
    from pathlib import Path

    # trace_session_events checks writes via require_visible_trace_parent.
    # edge_projection_jobs has different read/write rules. archive_evidence is SELECT-only.
    for filename, policies in _STATIC_POLICIES.items():
        path = Path(__file__).with_name(filename)
        yield path, _render_policies(path.read_text(encoding="utf-8"), policies)


if __name__ == "__main__":
    for path, ddl in generated_schemas():
        path.write_text(ddl, encoding="utf-8")
