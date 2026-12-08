"""Canonical tenant and owner policy SQL for SQL storage adapters."""

from __future__ import annotations

import re

TENANT_PREDICATE = "account_id = current_setting('app.account_id', true)"
_OWNER_PREDICATE = """account_id = current_setting('app.account_id', true)
        AND (
            current_setting('app.scope_mode', true) IN ('tenant_admin', 'system_worker')
            OR (owner_space <> '' AND {owner} = ANY(
                COALESCE(NULLIF(current_setting('app.owner_spaces', true), ''), '{{}}')::text[]))
        )"""
OWNER_PREDICATE = _OWNER_PREDICATE.format(owner="owner_space")
_CANONICAL_OWNER = """CASE
    WHEN left(owner_space, 5) = 'user_' THEN 'user:' || substr(owner_space, 6)
    WHEN left(owner_space, 6) = 'agent_' THEN 'agent:' || substr(owner_space, 7)
    ELSE owner_space END"""


def policy_sql(table: str, predicate: str, *, policy: str = "tenant_isolation") -> str:
    for identifier in (table, policy):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", identifier):
            raise ValueError("Invalid SQL policy identifier")
    return f"""
ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS {policy} ON {table};
CREATE POLICY {policy} ON {table}
    USING ({predicate})
    WITH CHECK ({predicate});
"""


def owner_policy_sql(table: str, *, policy: str = "tenant_isolation", legacy_owner_aliases: bool = False) -> str:
    predicate = _OWNER_PREDICATE.format(owner=_CANONICAL_OWNER) if legacy_owner_aliases else OWNER_PREDICATE
    return policy_sql(table, predicate, policy=policy)


def tenant_policy_sql(table: str, *, policy: str = "tenant_isolation") -> str:
    return policy_sql(table, TENANT_PREDICATE, policy=policy)
