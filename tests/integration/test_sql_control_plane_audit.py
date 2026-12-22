"""Transactional account audit and index upgrades."""
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from core.models import RequestContext, Role
from fs.sql_adapter.schema import ensure_control_plane_schema
from server.api_keys import APIKeyManager
from server.audit import AuditService, IdentityAuditContext
from server.tenant_admin import TenantAdminService

psycopg2 = pytest.importorskip("psycopg2")


def test_audit_index_upgrade(control_store, registry_connection):
    with registry_connection.cursor() as cur:
        cur.execute("DROP INDEX idx_cp_audit_account_action_result_ts")
        cur.execute("SELECT current_schema()")
        schema, = cur.fetchone()
    registry_connection.commit()
    dsn = os.environ.get("TEST_OPENGAUSS_CONNECTION_STRING") or os.environ["TEST_SQL_CONNECTION_STRING"]
    ready = Barrier(2)

    def initialize():
        with closing(psycopg2.connect(dsn)) as conn:
            with conn.cursor() as cur:
                cur.execute("SET search_path TO " + schema)
            conn.commit()
            ready.wait(timeout=10)
            ensure_control_plane_schema(conn, control_store.sql_dialect)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(initialize) for _ in range(2)]
        for future in futures:
            future.result()
    control_store._ensure_table(control_plane_only=True)
    with registry_connection.cursor() as cur:
        cur.execute("""SELECT indexdef FROM pg_indexes WHERE schemaname=current_schema()
                       AND tablename='cp_audit_logs' AND indexname='idx_cp_audit_account_action_result_ts'""")
        assert '(account_id, action, result, timestamp)' in cur.fetchone()[0].replace('"', '')


def test_account_creation_audits_created_account(control_store):
    APIKeyManager(control_store).create_account(
        "tenant_a", "alice", audit={"target": "account:tenant_b", "actor": "ops"},
    )
    event, = AuditService(control_store).list_logs("tenant_a")
    assert (event["action"], event["target"], event["actor"]) == ("account_created", "account:tenant_a", "ops")
    assert event["details"] == {"admin_user_id": "alice"}


def test_account_creation_defaults(control_store):
    APIKeyManager(control_store).create_account("tenant", "alice")
    event, = AuditService(control_store).list_logs("tenant")
    assert (event["action"], event["actor"], event["target"]) == ("account_created", "system", "account:tenant")
    assert event["details"] == {"admin_user_id": "alice"}


def test_committed_account_mutations_audit_success(control_store):
    manager = APIKeyManager(control_store)
    context = IdentityAuditContext(actor="operator", result="failed")
    manager.create_account("tenant", "alice", audit=context)
    manager.set_account_status("tenant", "suspended", audit=context)
    events = AuditService(control_store).list_logs("tenant")
    assert [(e["action"], e["actor"], e["result"]) for e in events] == [
        ("account_created", "operator", "success"),
        ("account_status_changed", "operator", "success"),
    ]


def test_admin_account_transaction(control_store, monkeypatch):
    manager = APIKeyManager(control_store)
    audit = AuditService(control_store)
    admin = TenantAdminService(manager, control_store, audit)
    ctx = RequestContext("tenant", "operator", "agent", "s", "trace", role=Role.ROOT)

    def fail(*args):
        raise RuntimeError("audit failed")

    with monkeypatch.context() as patch:
        patch.setattr(type(control_store.sql_dialect), "insert_audit_log", fail)
        with pytest.raises(RuntimeError, match="audit failed"):
            admin.create_account(ctx, "tenant", "alice")
    admin.create_account(ctx, "tenant", "alice")
    account = manager.get_account("tenant")
    with monkeypatch.context() as patch:
        patch.setattr(type(control_store.sql_dialect), "insert_audit_log", fail)
        with pytest.raises(RuntimeError, match="audit failed"):
            admin.suspend_account(ctx, "tenant")
    assert manager.get_account("tenant") == account
    revision = admin.suspend_account(ctx, "tenant")["authz_rev"]
    events = audit.list_logs("tenant")
    assert all((e["actor"], e["trace_id"]) == ("operator", "trace") for e in events)
    assert [(e["action"], e["target"], e["details"]) for e in events] == [
        ("account_created", "account:tenant", {"admin_user_id": "alice"}),
        ("account_suspended", "account:tenant", {"status": "suspended", "authz_rev": revision}),
    ]


@pytest.mark.parametrize('action', [None, 'account_status_changed', 'account_suspended'])
def test_account_status_audit(control_store, action):
    store = control_store
    APIKeyManager(store).create_account('tenant', 'alice')
    revision = store.get_account('tenant')['authz_rev'] + 1
    context = IdentityAuditContext(actor='operator', action=action, trace_id='trace',
                                   details={'reason': 'maintenance', 'status': 'active', 'authz_rev': 0})
    store.set_account_status('tenant', 'suspended', audit=context)
    _, event = AuditService(store).list_logs('tenant')
    assert event['action'] == (action or 'account_status_changed')
    assert (event['actor'], event['trace_id'], event['target']) == ('operator', 'trace', 'account:tenant')
    assert event['details'] == {'reason': 'maintenance', 'status': 'suspended', 'authz_rev': revision}


@pytest.mark.parametrize("target, expected_action, extra", [
    ("accounts", "account_suspended", {"reason": "other"}),
    ("account:other", "account_status_changed", {}),
])
def test_status_audit_uses_updated_account(control_store, target, expected_action, extra):
    manager = APIKeyManager(control_store)
    manager.create_account("tenant", "alice")
    context = IdentityAuditContext(
        actor="operator", target=target, action="account_suspended", details={"reason": "other"},
    )
    account = manager.set_account_status("tenant", "suspended", audit=context)
    _, event = AuditService(control_store).list_logs("tenant")
    assert (event["target"], event["action"]) == ("account:tenant", expected_action)
    assert event["details"] == {**extra, "status": "suspended", "authz_rev": account["authz_rev"]}


def test_repeated_status_with_explicit_audit(control_store):
    manager = APIKeyManager(control_store)
    manager.create_account("tenant", "alice")
    first = manager.set_account_status("tenant", "suspended")
    manager.set_account_status("tenant", "suspended")
    manager.set_account_status("tenant", "suspended", audit={"actor": "operator"})
    _, changed, repeated = AuditService(control_store).list_logs("tenant")
    assert (changed["actor"], repeated["actor"]) == ("system", "operator")
    assert changed["details"] == repeated["details"] == {"status": "suspended", "authz_rev": first["authz_rev"]}
