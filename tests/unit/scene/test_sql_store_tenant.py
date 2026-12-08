"""Unit regressions for scene SQL tenant selection and account-fence reuse."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.tenant_scope import DBTenantScope, current_tenant_scope, tenant_scope
from fs.sql_adapter.tenant_fence import account_fence_held
from scene.models import SceneSnapshot
from scene.sql_store import SQLSceneJobStore, SQLSceneRepository


def _fake_pool(rows_by_query, *, has_cp_accounts=True, dsn_params=None):
    executed = []
    dsn = dsn_params or {"host": "127.0.0.1", "hostaddr": "", "port": "5432", "dbname": "ogmem"}

    def make_conn():
        conn = MagicMock()
        conn.closed = 0
        conn.get_dsn_parameters.return_value = dict(dsn)
        cursor = MagicMock()

        def execute(query, params=()):
            executed.append((query, params))
            cursor._rows = list(rows_by_query(query, params))

        cursor.execute.side_effect = execute
        cursor.fetchall.side_effect = lambda: list(getattr(cursor, "_rows", []))
        cursor.fetchone.side_effect = lambda: (getattr(cursor, "_rows", [None])[0] if getattr(cursor, "_rows", []) else None)
        cursor.rowcount = 1
        conn.cursor.return_value.__enter__.return_value = cursor
        return conn

    pool = MagicMock()
    pool.get_connection.side_effect = make_conn
    pool.sql_dialect.table_exists.return_value = has_cp_accounts
    pool.sql_dialect.prepare_schema.side_effect = lambda s: s
    return pool, executed


def _store_without_schema(cls, pool):
    store = cls.__new__(cls)
    store.pool = pool
    return store


@pytest.mark.parametrize(
    ("scope", "has_cp", "expected_fragment", "expected_params"),
    [
        ("all", True, "cp_accounts", ()),
        ("allow:team-b", True, "work.account_id = ANY(%s)", (["team-b"],)),
        ("deny:team-a", True, "work.account_id <> ALL(%s)", (["team-a"],)),
        ("allow:team-b", False, "WHERE work.account_id = ANY(%s)", (["team-b"],)),
        ("deny:team-a", False, "WHERE work.account_id <> ALL(%s)", (["team-a"],)),
    ],
)
def test_scene_accounts_apply_tenant_selection(monkeypatch, scope, has_cp, expected_fragment, expected_params):
    monkeypatch.setenv("OGMEM_TENANT_SCOPE", scope)
    pool, executed = _fake_pool(lambda q, p: [("team-b",)], has_cp_accounts=has_cp)
    store = _store_without_schema(SQLSceneJobStore, pool)

    accounts = store._accounts()

    assert accounts == ["team-b"]
    query, params = executed[-1]
    assert expected_fragment in query
    assert params == expected_params


def test_publish_projection_shares_outer_account_fence_and_scopes_worker(monkeypatch):
    def rows(query, params):
        if "SELECT revision, lexical_revision" in query:
            return [(1, -1)]
        return [(True,)]

    pool, executed = _fake_pool(rows)
    repo = _store_without_schema(SQLSceneRepository, pool)
    bind_calls = []

    def fake_bind(conn, acct, *, wait_for_fence=True):
        bind_calls.append((acct, wait_for_fence, any("statement_timeout" in q for q, _ in executed)))

    monkeypatch.setattr("scene.sql_store.PoolAdapterMixin.bind_tenant", fake_bind)

    same_db_conn = SimpleNamespace(
        closed=0,
        get_dsn_parameters=lambda: {"host": "127.0.0.1", "hostaddr": "", "port": "5432", "dbname": "ogmem"},
    )
    other_db_conn = SimpleNamespace(
        closed=0,
        get_dsn_parameters=lambda: {"host": "127.0.0.1", "hostaddr": "", "port": "5433", "dbname": "other"},
    )
    snapshot = SceneSnapshot("team-b", "user:alice", 1)
    observed = {}

    def publish(current):
        observed["same_db_held"] = account_fence_held(same_db_conn, "team-b")
        observed["other_db_held"] = account_fence_held(other_db_conn, "team-b")
        observed["scope"] = current_tenant_scope()

    # Background worker path (no outer tenant_scope)
    assert repo.publish_projection(snapshot, publish) is True
    assert observed == {
        "same_db_held": True,
        "other_db_held": False,
        "scope": DBTenantScope("team-b", "system_worker"),
    }
    assert account_fence_held(same_db_conn, "team-b") is False
    assert current_tenant_scope() is None

    # Authenticated request path preserves existing strict scope
    strict = DBTenantScope("team-b", "strict", ("user:alice",), user_id="alice")
    with tenant_scope(strict):
        assert repo.publish_projection(snapshot, publish) is True
        assert observed["same_db_held"] is True
        assert observed["scope"] == strict
    assert account_fence_held(same_db_conn, "team-b") is False
    assert bind_calls == [("team-b", False, True), ("team-b", False, True)]
