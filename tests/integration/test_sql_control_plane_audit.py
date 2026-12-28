"""Transactional account audit and index upgrades."""
import copy
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from threading import Barrier
from types import MappingProxyType
from unittest.mock import ANY, MagicMock, patch

import pytest

from core.models import RequestContext, Role
from fs.sql_adapter.dialect import resolve_sql_dialect
from fs.sql_adapter.schema import ensure_control_plane_schema
from server import sql_control_plane_store as sql_store
from server.api_keys import APIKeyManager
from server.audit import AuditService, IdentityAuditContext
from server.tenant_admin import TenantAdminService

psycopg2 = pytest.importorskip("psycopg2")


def test_audit_index_upgrade(control_store, registry_connection):
    with registry_connection.cursor() as cur:
        cur.execute("DROP INDEX idx_cp_audit_account_lifecycle_rev")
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
        cur.execute("SELECT indexdef FROM pg_indexes WHERE schemaname=current_schema() AND tablename='cp_audit_logs' AND indexname='idx_cp_audit_account_lifecycle_rev'")
        assert '(account_id, lifecycle_rev)' in cur.fetchone()[0].replace('"', '')
        cur.execute("""SELECT indexdef FROM pg_indexes WHERE schemaname=current_schema()
                       AND tablename='cp_audit_logs' AND indexname='idx_cp_audit_account_action_result_ts'""")
        assert '(account_id, action, result, timestamp)' in cur.fetchone()[0].replace('"', '')


def test_account_creation_audits_created_account(control_store):
    APIKeyManager(control_store).create_account(
        "tenant_a", "alice", audit={"target": "account:tenant_b", "actor": "ops"},
    )
    event, = AuditService(control_store).list_logs("tenant_a")
    assert (event["action"], event["target"], event["actor"]) == ("account_created", "account:tenant_a", "ops")
    assert event["details"] == {"admin_user_id": "alice", "admin_identity_gen": ANY}


def test_account_creation_defaults(control_store):
    APIKeyManager(control_store).create_account("tenant", "alice")
    event, = AuditService(control_store).list_logs("tenant")
    assert (event["action"], event["actor"], event["target"]) == ("account_created", "system", "account:tenant")
    assert event["details"] == {"admin_user_id": "alice", "admin_identity_gen": ANY}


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
        ("account_created", "account:tenant", {"admin_user_id": "alice", "admin_identity_gen": ANY}),
        ("account_suspended", "account:tenant", {"status": "suspended", "authz_rev": revision}),
    ]


@pytest.mark.parametrize('registry_write', [False, True])
@pytest.mark.parametrize('action', [None, 'account_status_changed', 'account_suspended'])
def test_account_status_audit(control_store, registry_write, action):
    store = control_store
    APIKeyManager(store).create_account('tenant', 'alice')
    revision = store.get_account('tenant')['authz_rev'] + 1
    context = IdentityAuditContext(actor='operator', action=action, trace_id='trace',
                                   details={'reason': 'maintenance', 'status': 'active', 'authz_rev': 0})
    if registry_write:
        (registry := store.read_json(path := store.global_accounts_path(), {}))['accounts']['tenant']['status'] = 'suspended'
        store.write_json(path, registry, audit=context)
    else:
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
AGE_ACCOUNT = "UPDATE cp_accounts SET created_at=created_at - interval '5 milliseconds' WHERE account_id='tenant'"
ReadOnlyDict = type('ReadOnlyDict', (dict,), dict(update=MagicMock(side_effect=TypeError), __setitem__=MagicMock(side_effect=TypeError)))
class TestRegistryAudit:
    pool = pytest.fixture(lambda self, request: ((executor := ThreadPoolExecutor(1)), request.addfinalizer(executor.shutdown))[0])
    ctx = pytest.fixture(lambda self: RequestContext('tenant', 'operator', 'agent', 's', 'trace', role=Role.ROOT))
    @pytest.fixture
    def sql(self, registry_connection):
        def execute(statement, params=None):
            with registry_connection, registry_connection.cursor() as cur:
                cur.execute(statement, params)
                return cur.fetchall() if cur.description else None
        return execute
    manager = pytest.fixture(lambda self, control_store, request: ((keys := APIKeyManager(control_store)).create_account('tenant', getattr(request, 'param', 'alice')), keys)[1])
    bob = pytest.fixture(lambda self, manager: manager.register_user('tenant', 'bob'))
    @pytest.mark.parametrize('bootstrap', [True, False])
    def test_orphan_registry_replay(self, control_store, sql, bootstrap):
        keys, (data := control_store.read_json(path := control_store.users_path('orphan'), {}))['users']['bob'] = APIKeyManager(control_store), dict(role='user', key='old')
        assert (replay := copy.deepcopy(data)) and control_store.write_json(path, data) and keys.delete_user('orphan', 'bob') and sql("SELECT lifecycle_rev FROM cp_audit_logs WHERE account_id='orphan' ORDER BY lifecycle_rev") == [(1,), (2,)] and control_store.write_json(path, replay) is False and sql("SELECT user_id FROM cp_users WHERE account_id='orphan'") == []
        control_store.create_account_with_admin('orphan', 'alice', 'admin-key') if bootstrap else control_store.write_json(control_store.global_accounts_path(), {'accounts': {'orphan': {}}})
        assert sql("SELECT registry_rev FROM cp_accounts WHERE account_id='orphan'") == [(3 if bootstrap else 2,)] and pytest.raises(ValueError, control_store.write_json, path, replay).match('Registry write conflict')
        assert sql("SELECT user_id FROM cp_users WHERE account_id='orphan'") == ([('alice',)] if bootstrap else []) and (fresh := control_store.read_json(path, {}))['users'].setdefault('bob', dict(role='user', key='new')) and control_store.write_json(path, fresh) is True
        assert fresh['users']['bob'].update(role='admin') is None and keys.set_role('orphan', 'bob', 'admin') and keys.set_role('orphan', 'bob', 'user')
        pytest.raises(ValueError, control_store.write_json, path, fresh).match('Registry write conflict')
    @pytest.mark.parametrize('direct, skew', [(False, False), (True, False), (False, True), (True, True)])
    def test_pending_creation_after_delete(self, control_store, manager, sql, direct, skew):
        _, (a := copy.deepcopy(stale := control_store.read_json(path := control_store.users_path('tenant'), {})))['users']['bob'] = (sql("INSERT INTO cp_audit_logs(log_id,account_id,action,result,timestamp) SELECT 'future','tenant','user_deleted','success',now()+interval '1 hour' WHERE %s", (skew,))), dict(role='admin', key='old')
        assert (b := copy.deepcopy(a)) and control_store.write_json(path, a) and (sql("DELETE FROM cp_users WHERE account_id='tenant' AND user_id='bob' RETURNING user_id") == [('bob',)] if direct else manager.delete_user('tenant', 'bob')) and control_store.write_json(path, b) is False and 'bob' not in (fresh := control_store.read_json(path, {}))['users']
        for edit in (False, True):
            assert ((snapshot := copy.deepcopy(stale))['users']['alice'].update({'key': 'rotated'} if edit else {}) is None and control_store.write_json(path, snapshot) is edit) and snapshot['users'].update(bob=a['users']['bob']) is None and control_store.write_json(path, snapshot) is False
        with patch.object(control_store, 'read_json', return_value=stale):
            pytest.raises(ValueError, manager.register_user, 'tenant', 'bob').match('Registry write conflict')
        assert sql("SELECT user_id FROM cp_users WHERE account_id='tenant' AND user_id='bob'") == [] and ([e['action'] for e in AuditService(control_store).list_logs('tenant') if e['action'] == 'user_created'] == ['user_created']) and fresh['users'].setdefault('bob', dict(role='user', key='new')) and control_store.write_json(path, fresh) and manager.get_member_key('tenant', 'bob') == 'new'
    @pytest.mark.parametrize('wrap, reads', [(lambda a: a, 0), (dict, 0), (lambda a: {'users': a['users']}, 0), pytest.param(None, 0, id='json'), pytest.param(None, 10, id='json-evicted')])
    def test_registry_reread_preserves_identity(self, control_store, sql, bob, wrap, reads, pool):
        assert isinstance(a := control_store.read_json(path := control_store.users_path('tenant'), {}), dict) and json.loads(json.dumps(a)) == a and 'identity_gen' not in json.dumps(a) and all(control_store.read_json(control_store.users_path(f'other-{i}'), {}) == {'users': {}} for i in range(reads))
        def recreate():
            sql("DELETE FROM cp_users WHERE account_id='tenant' AND user_id='bob'")
            return control_store.write_json(path, {'users': {'bob': dict(a['users']['bob'], key='replacement')}})
        assert pool.submit(recreate).result() and (b := control_store.read_json(path, {}))['users']['bob'] == dict(a['users']['bob'], key='replacement')
        (a := a if wrap else json.loads(json.dumps(a)))['users']['bob']['role'] = 'admin'
        wrap or pytest.raises(ValueError, control_store.write_json, path, a).match('already exists')
        assert (control_store.write_json(path, wrap(a) if wrap else {'users': {'bob': a['users']['bob']}}) is False) and control_store.read_json(path, {})['users']['bob'] == dict(b['users']['bob'], role='user', key='replacement') and b.update(users=a['users']) is None and control_store.write_json(path, b) is False
        b['users'].update(sam={'key': 'sam'}), pytest.raises(ValueError, control_store.write_json, path, b).match('conflicting registry snapshots')
        assert control_store.read_json(path, {})['users']['bob'] == dict(a['users']['bob'], role='user', key='replacement')
    @pytest.mark.parametrize('order', [('bob', 'sam'), ('sam', 'bob')])
    def test_plain_batch_existing_user(self, control_store, bob, order):
        original, users = control_store.read_json(path := control_store.users_path('tenant'), {}), {uid: {'key': uid} for uid in order}
        pytest.raises(ValueError, control_store.write_json, path, {'users': users}).match('user already exists: bob')
        assert control_store.write_json(path, {'users': {'bob': users['bob']}}) is False and control_store.read_json(path, {}) == original
    @pytest.mark.parametrize('ids', [['bot'], ['bot2', 'bot3']])
    def test_empty_agent_registry(self, control_store, manager, ids, sql, admin, ctx):
        _, stale = (data := control_store.read_json(path := control_store.agents_path('tenant'), {})).setdefault('agents', {}).update({uid: {'owner_user_id': 'alice'} for uid in ids}), copy.deepcopy(data)
        assert control_store.write_json(path, data) and [e['details']['agents'] for e in AuditService(control_store).list_logs('tenant') if e['action'] == 'agent_created'] == [ids] and data['agents'][ids[0]].update(description='updated') is None and control_store.write_json(path, data) and (replacement := control_store.read_json(path, {}))['agents'][ids[0]]['description'] == 'updated'
        replacement['agents'] = {}
        assert control_store.write_json(path, replacement) is False if len(ids) == 1 else pytest.raises(ValueError, control_store.write_json, path, replacement).match('conflicting registry snapshots')
        assert sql("SELECT agent_id,status FROM cp_agents WHERE account_id='tenant' ORDER BY agent_id") == [(uid, 'active') for uid in ids] and data['agents'].clear() is None and control_store.write_json(path, data) and all(control_store.write_json(path, {'agents': {ids[0]: info}}) is False for info in (dict(owner_user_id='alice'), dict(status='deleted')))
        assert control_store.write_json(path, stale) is False if len(ids) == 1 else pytest.raises(ValueError, control_store.write_json, path, stale).match('agent no longer exists')
        assert sql("SELECT agent_id,status FROM cp_agents WHERE account_id='tenant' ORDER BY agent_id") == [(uid, 'deleted') for uid in ids] and set(admin.create_agent(ctx, 'tenant', ids[0], 'alice').keys()) == {"agent_id", "owner_user_id", "created_at"} and control_store.read_json(path, {})['agents'][ids[0]]['status'] == 'active'
    @pytest.mark.parametrize('wrap, target, missing', [(copy.deepcopy, 'alice', 'bob'), (lambda a: {'users': copy.copy(a['users'])}, 'bob', 'alice'), (lambda a: {'users': copy.deepcopy(a['users'])}, 'alice', 'bob')])
    def test_clear_users_with_copied_collection(self, control_store, bob, sql, wrap, target, missing):
        b, stale, _ = wrap(a := control_store.read_json(path := control_store.users_path('tenant'), {})), json.loads(json.dumps(a)), a['users'].clear()
        assert control_store.write_json(path, a)
        (empty := control_store.read_json(path, {}))['users'] = stale['users']
        pytest.raises(ValueError, control_store.write_json, path, empty).match('conflicting registry snapshots'), pytest.raises(ValueError, control_store.write_json, path, stale).match('user no longer exists')
        assert control_store.write_json(path, b) is False and control_store.write_json(path, {'users': {'bob': stale['users']['bob']}}, audit=dict(action='user_created', target='user:alice')) is False
        pytest.raises(ValueError, control_store.write_json, path, stale, audit=dict(action='user_created', target=f'user:{target}')).match(f'user no longer exists: {missing}')
        assert sql("SELECT user_id FROM cp_users WHERE account_id='tenant'") == [] and (fresh := control_store.read_json(path, {}))['users'].setdefault('new_user', {'key': 'new'}) and control_store.write_json(path, fresh) and set(control_store.read_json(path, {})['users']) == {'new_user'}
    def test_initial_admin_snapshot_conflict(self, control_store, sql):
        (agents := control_store.read_json(a := control_store.agents_path('tenant'), {}))['agents']['bot'], (users := control_store.read_json(u := control_store.users_path('tenant'), {}))['users']['bob'] = dict(owner_user_id='bob'), dict(key='stale')
        control_store.create_account_with_admin('tenant', 'bob', 'admin-key')
        assert all(pytest.raises(ValueError, control_store.write_json, path, data).match('^Registry write conflict$') for path, data in ((a, agents), (u, users)))
        assert sql("SELECT agent_id FROM cp_agents WHERE account_id='tenant'") == [] and sql("SELECT role, key FROM cp_users WHERE account_id='tenant' AND user_id='bob'") == [('admin', 'admin-key')]
    def test_owner_replacement(self, control_store, manager, admin, ctx, bob, sql):
        sql("UPDATE cp_users SET identity_gen='' WHERE account_id='tenant'"), admin.create_agent(ctx, 'tenant', 'bot', 'alice')
        (stale := (read := control_store.read_json)(path := control_store.agents_path('tenant'), {}))['agents']['bot']['owner_user_id'] = 'bob'
        def race(key, default): return (manager.delete_user('tenant', 'bob'), manager.register_user('tenant', 'bob'), read(key, default))[-1] if key == path else read(key, default)
        with patch.object(control_store, 'read_json', race):
            pytest.raises(ValueError, admin.update_agent, ctx, 'tenant', 'bot', 'bob').match('Registry write conflict'), pytest.raises(ValueError, admin.create_agent, ctx, 'tenant', 'bot2', 'bob').match('Registry write conflict')
        pytest.raises(ValueError, control_store.write_json, path, stale).match('Registry write conflict')
        assert sql("SELECT agent_id,owner_user_id FROM cp_agents WHERE account_id='tenant'") == [('bot', 'alice')] and admin.update_agent(ctx, 'tenant', 'bot', 'bob')['owner_user_id'] == 'bob' and admin.update_agent(ctx, 'tenant', 'bot', 'alice')['owner_user_id'] == 'alice'
    def test_batch_lifecycle_queries(self, control_store, manager, sql):
        (data := control_store.read_json(path := control_store.users_path('tenant'), {}))['users'].update({f'u{i}': {'key': f'u{i}'} for i in range(250)}), manager.register_user('tenant', 'other')
        with patch.object(control_store, '_registry_rev', wraps=control_store._registry_rev) as rev, patch.object(control_store, '_identity_audits', wraps=control_store._identity_audits) as audits:
            assert control_store.write_json(path, data) and rev.call_count == audits.call_count == 1 and data['users'].update({f'u{i}': dict(data['users'][f'u{i}'], key=f'new{i}') for i in range(3)}) is None and control_store.write_json(path, data) and audits.call_count == 2
        assert all(data['users'].pop(uid) for uid in set(data['users']) - {'alice'})
        fetched, [(batch_id,)] = [], sql("SELECT log_id FROM cp_audit_logs WHERE account_id='tenant' AND action='user_created' AND target IN ('users','account:tenant')")
        def track(cur, *args, query=control_store._identity_audits, **kwargs):
            return query(MagicMock(wraps=cur, fetchall=lambda: (fetched.append(rows := cur.fetchall()), rows)[1]), *args, **kwargs)
        with patch.object(control_store, '_identity_audits', track), patch.object(sql_store, 'decode_json_value', wraps=sql_store.decode_json_value) as decode:
            assert control_store.write_json(path, data)
        assert [sum(row[0] == batch_id for row in page) for page in fetched] == [1, 0, 0] and sum('registered_identity_gen' in str(call.args[0]) for call in decode.call_args_list) == 1 and AuditService(control_store).list_logs('tenant')[-1]['details']['removed_registrations'] == 250
    @pytest.mark.parametrize('error,message,calls', [(ValueError, 'Registry read conflict', 6), (RuntimeError, 'statement timeout', 1)])
    def test_registry_read_failure(self, control_store, manager, bob, admin, ctx, sql, error, message, calls):
        for call, params in ((control_store.read_json, (control_store.users_path('tenant'), {})), (manager.set_role, ('tenant', 'bob', 'admin')), (admin.set_role, (ctx, 'tenant', 'bob', 'admin')), (admin.rotate_user_key, (ctx, 'tenant', 'bob'))):
            with patch.object(control_store, '_registry_rev', side_effect=range(6) if error is ValueError else error(message)) as rev:
                pytest.raises(error, call, *params).match(f'^{message}$')
            assert rev.call_count == calls and sql("SELECT count(*) FROM cp_audit_logs WHERE result='not_found'") == [(0,)]
    def test_role_commit_during_registry_read(self, control_store, manager, bob, pool):
        def promote(cur, account_id, lock=False, read=control_store._registry_rev):
            rev = read(cur, account_id, lock)
            return rev if hook.call_count != 1 else (pool.submit(manager.set_role, account_id, 'bob', 'admin').result(), rev)[1]
        with patch.object(control_store, '_registry_rev', side_effect=promote) as hook:
            data = control_store.read_json(path := control_store.users_path('tenant'), {})
        assert (bob_row := data['users']['bob'])['role'] == 'admin' and bob_row.update(role='user') is None and control_store.write_json(path, data) and control_store.read_json(path, {})['users']['bob']['role'] == 'user'
    @pytest.mark.parametrize('confirmed, new_role, audit', [('admin', 'user', None), ('user', 'admin', dict(action='role_changed', target='user:bob'))])
    def test_reuse_confirmed_role(self, control_store, manager, bob, confirmed, new_role, audit):
        first, second = control_store.read_json(path := control_store.users_path('tenant'), {}), control_store.read_json(path, {})
        first['users']['bob']['role'], second['users']['bob']['role'] = 'admin', confirmed
        assert control_store.write_json(path, first) and all(manager.set_role('tenant', 'alice', role) for role in ('user', 'admin')) and (audit is None or manager.set_role('tenant', 'bob', 'user')) and control_store.write_json(path, second, audit=audit)
        assert second['users']['bob'].update(role=new_role) is None and control_store.write_json(path, second) and control_store.read_json(path, {})['users']['bob']['role'] == new_role
        second['users']['alice'].update(role='user'), pytest.raises(ValueError, control_store.write_json, path, second).match('Registry write conflict')
    def test_inner_copy_role_commit(self, control_store, bob):
        (users := copy.copy((a := control_store.read_json(path := control_store.users_path('tenant'), {}))['users']))['bob']['role'] = 'admin'
        assert control_store.write_json(path, {'users': users}) and a['users']['bob'].update(role='user') is None and control_store.write_json(path, a) is False and control_store.read_json(path, {})['users']['bob']['role'] == 'admin'
    def test_clear_users_invalidates_shallow_copy(self, control_store, bob, sql):
        (replacement := control_store.read_json(path := control_store.users_path('tenant'), {}))['users'] = {}
        pytest.raises(ValueError, control_store.write_json, path, replacement).match('conflicting registry snapshots')
        assert sql("SELECT status, (SELECT count(*) FROM cp_audit_logs WHERE account_id='tenant' AND action='user_deleted') FROM cp_users WHERE account_id='tenant' AND user_id='bob'") == [('active', 0)] and (a := control_store.read_json(path, {}))['users'].clear() is None and (b := {'users': copy.copy(a['users'])}) and control_store.write_json(path, a)
        pytest.raises(ValueError, control_store.write_json, path, b).match('conflicting registry snapshots')
        assert sql("SELECT user_id FROM cp_users WHERE account_id='tenant'") == [] and (a := copy.deepcopy(copy.copy(a)))['users'].update(new={'key': 'fresh'}, bob={'key': 'readded'}) is None and control_store.write_json(path, a)
    @pytest.mark.parametrize('wrap', [lambda a: a, dict, copy.copy, copy.deepcopy, pytest.param(MappingProxyType, id='readonly-user'), ReadOnlyDict])
    def test_reuse_registry_after_role_change(self, control_store, bob, wrap, sql):
        _, b = sql("UPDATE cp_users SET identity_gen='' WHERE account_id='tenant' AND user_id='bob'"), wrap(a := control_store.read_json(path := control_store.users_path('tenant'), {}))
        b['users']['bob'] = wrap(dict(b['users']['bob'], created_at=''))
        assert control_store.write_json(path, b) and (stamp := control_store.read_json(path, {})['users']['bob']['created_at']) and b['users']['bob']['created_at'] == stamp
        (replay := copy.deepcopy(a if wrap in (MappingProxyType, ReadOnlyDict) else b))['users']['bob']['role'] = 'admin'
        for data, uid, change in ((b, 'alice', dict(key='new')), (b, 'bob', dict(role='admin')), (b if wrap is copy.deepcopy else a, 'bob', dict(role='user'))):
            data['users'][uid] = wrap({**data['users'][uid], **change})
            assert control_store.write_json(path, data) and (users := control_store.read_json(path, {})['users'])[uid].items() >= change.items() and users['bob']['created_at'] == stamp
        pytest.raises(ValueError, control_store.write_json, path, replay).match('Registry write conflict')
        assert control_store.read_json(path, {})['users']['bob']['role'] == 'user' and sorted((e['action'], e['details'].get('role')) for e in AuditService(control_store).list_logs('tenant') if e['action'] in ('role_changed', 'user_updated') and e['details']['users'] == ['bob']) == [('role_changed', 'admin'), ('role_changed', 'user'), ('user_updated', None)]
    admin = pytest.fixture(lambda self, control_store: TenantAdminService(APIKeyManager(control_store), control_store, AuditService(control_store)))
    @pytest.mark.parametrize('role', ['ADMIN', 'MEMBER'])
    def test_admin_identity_transaction(self, ctx, control_store, admin, monkeypatch, role, sql):
        def check_rollback(operation, *args):
            account = (manager := APIKeyManager(control_store)).get_account('tenant')
            with monkeypatch.context() as patch, pytest.raises(RuntimeError, match='audit failed'):
                patch.setattr(type(control_store.sql_dialect), 'insert_audit_log', MagicMock(side_effect=RuntimeError('audit failed'))), operation(ctx, 'tenant', *args)
            assert manager.get_account('tenant') == account
        admin.create_account(ctx, 'tenant', 'alice'), check_rollback(admin.create_user, 'bob', 'ADMIN')
        assert (created := admin.create_user(ctx, 'tenant', 'bob', role))['role'] == role
        generation, gen = control_store.read_json(control_store.users_path('tenant'), {})['users']['bob']['created_at'], sql("SELECT identity_gen FROM cp_users WHERE account_id='tenant' AND user_id='bob'")[0][0]
        check_rollback(admin.rotate_user_key, 'bob'), check_rollback(admin.suspend_account)
        assert APIKeyManager(control_store).resolve_user_key(created['user_key'])['user_id'] == 'bob'
        for operation, args in [(admin.rotate_user_key, ('bob',)), (admin.set_role, ('bob', 'member')), (admin.delete_user, ('bob',)), (admin.create_agent, ('bot', 'alice')), (admin.update_agent, ('bot', '')), (admin.delete_user, ('bob',)), (admin.set_role, ('bob', 'admin'))]:
            operation(ctx, 'tenant', *args)
        rev, events = admin.suspend_account(ctx, 'tenant')['authz_rev'], AuditService(control_store).list_logs('tenant')
        assert len(events) == 10 and all((e['actor'], e['trace_id']) == ('operator', 'trace') for e in events) and (sorted(e['action'] for e in events if e['result'] == 'not_found') == ['role_changed', 'user_deleted'])
        assert sorted((e['action'], e['target'], e['details']) for e in events if e['result'] == 'success') == [('account_created', 'account:tenant', {'admin_user_id': 'alice', 'admin_identity_gen': ANY}), ('account_suspended', 'account:tenant', {'status': 'suspended', 'authz_rev': rev}), ('agent_created', 'agent:bot', {'agents': ['bot'], 'owner_user_id': 'alice'}), ('agent_updated', 'agent:bot', {'agents': ['bot'], 'owner_user_id': ''}), ('role_changed', 'user:bob', {'users': ['bob'], 'role': 'MEMBER'}), ('user_created', 'user:bob', {'users': ['bob'], 'role': created['role'], 'registered_created_at': {'bob': generation}, 'registered_identity_gen': {'bob': gen}}), ('user_deleted', 'user:bob', {'users': ['bob'], 'soft_delete': True, 'soft_deleted_users': ['bob']}), ('user_key_rotated', 'user:bob', {'users': ['bob']})]
    def test_explicit_identity_audit(self, ctx, control_store, admin, manager):
        _, rev = admin.create_agent(ctx, 'tenant', 'bot', 'alice'), control_store.get_account('tenant')['authz_rev']
        assert admin.set_role(ctx, 'tenant', 'alice', 'admin')['updated']
        admin.update_agent(ctx, 'tenant', 'bot', 'alice')
        assert all(pytest.raises(FileNotFoundError, operation, ctx, 'tenant', 'missing') for operation in (admin.rotate_user_key, admin.update_agent)) and control_store.get_account('tenant')['authz_rev'] == rev
        assert sorted((e['action'], e['target'], e['result']) for e in AuditService(control_store).list_logs('tenant') if (e['actor'], e['trace_id']) == ('operator', 'trace')) == [('agent_created', 'agent:bot', 'success'), ('agent_updated', 'agent:bot', 'success'), ('agent_updated', 'agent:missing', 'not_found'), ('role_changed', 'user:alice', 'success'), ('user_key_rotated', 'user:missing', 'not_found')]
    def test_registration_binds_audit(self, manager, control_store):
        _, (_, event) = manager.register_user('tenant', 'bob', audit=dict(actor='op', trace_id='tr', action='user_key_rotated', target='user:alice')), AuditService(control_store).list_logs('tenant')
        assert (event['action'], event['target'], event['actor'], event['trace_id']) == ('user_created', 'user:bob', 'op', 'tr')
    @pytest.mark.parametrize('initial_role', ['admin', 'user'])
    def test_role_update_preserves_agent_snapshot(self, manager, control_store, initial_role):
        _, _, data = manager.set_role('tenant', 'alice', initial_role), control_store.write_json(path := control_store.agents_path('tenant'), {'agents': {'bot': {'created_at': '2026-01-01T00:00:00Z'}}}), control_store.read_json(path, {})
        assert manager.set_role('tenant', 'alice', 'admin')
        _, data['agents']['bot']['owner_user_id'] = manager.delete_user('tenant', 'missing', preserve_admin=True), 'alice'
        assert control_store.write_json(path, data) and control_store.read_json(path, {})['agents']['bot']['owner_user_id'] == 'alice'
    def test_unchanged_roles(self, manager, control_store, sql):
        assert manager.set_role('tenant', 'alice', 'admin') is True
        control_store.write_json(control_store.users_path('tenant'), {'users': {'bob': {'key': 'bob', 'created_at': '2026-01-01T00:00:00Z'}}})
        assert manager.set_role('tenant', 'bob', '') is True and sql("SELECT user_id, role FROM cp_users WHERE account_id='tenant' AND status='active' ORDER BY user_id") == [('alice', 'admin'), ('bob', 'user')]
    @pytest.mark.parametrize('via_admin', [True, False])
    def test_empty_role_repair(self, control_store, manager, admin, ctx, sql, via_admin, bob):
        sql("UPDATE cp_users SET role='' WHERE account_id='tenant' AND user_id='bob'"), manager.register_user('tenant', 'sam')
        assert (data := control_store.read_json(path := control_store.users_path('tenant'), {}))['users']['bob']['role'] == ''
        pytest.raises(ValueError, control_store.write_json, path, data, audit=IdentityAuditContext(actor='operator', action='role_changed', target='user:bob')).match('Registry write conflict')
        assert sql("SELECT role FROM cp_users WHERE account_id='tenant' AND user_id='bob'") == [('',)] and sql("SELECT count(*) FROM cp_audit_logs WHERE account_id='tenant' AND target='user:bob' AND action='role_changed'") == [(0,)]
        assert (admin.set_role(ctx, 'tenant', 'bob', 'MEMBER')['updated'] if via_admin else manager.set_role('tenant', 'bob', 'user')) and sql("SELECT role FROM cp_users WHERE account_id='tenant' AND user_id='bob'") == [('user',)]
    @pytest.mark.parametrize('field, value', [('role', 'admin'), ('created_at', '2025-01-01T00:00:00+00:00')])
    def test_concurrent_same_role(self, manager, control_store, monkeypatch, field, value, bob, pool):
        def after_correction(path, data, write=control_store.write_json, **kwargs):
            (current := pool.submit(control_store.read_json, path, {}).result())['users']['bob'].update({field: value}), pool.submit(write, path, current).result()
            return write(path, data, **kwargs)
        monkeypatch.setattr(control_store, 'write_json', after_correction)
        assert (manager.set_role('tenant', 'bob', 'admin', audit=None) is True if field == 'role' else pytest.raises(ValueError, manager.set_role, 'tenant', 'bob', 'admin').match('Registry write conflict')) and control_store.read_json(control_store.users_path('tenant'), {})['users']['bob'][field] == value
    @pytest.mark.parametrize('extra', [{}, *(dict(action='role_changed', target=t) for t in ('users', 'user:bob'))])
    def test_repeat_role_with_actor(self, manager, control_store, extra, bob):
        assert manager.set_role('tenant', 'alice', 'admin', audit=dict(actor='op', trace_id='tr', **extra)) is True and len(events := AuditService(control_store).list_logs('tenant')) == 3 and ((event := events[2])['target'], event['action'], event['actor'], event['trace_id'], event['details']['role']) == ('user:alice', 'role_changed', 'op', 'tr', 'admin')
    @pytest.mark.parametrize('uid, action, role', [('bob', 'user_created', 'ADMIN'), ('alice', 'user_key_rotated', 'admin')])
    def test_repeat_role_in_batch(self, manager, control_store, uid, action, role):
        (data := control_store.read_json(path := control_store.users_path('tenant'), {}))['users'].setdefault(uid, {'created_at': '2026-01-01T00:00:00Z'})['key'] = 'new'
        _, (repeated, other) = (control_store.write_json(path, data, audit=dict(action='role_changed', target='user:alice', actor='op', trace_id='tr', details={'role': role}))), sorted(AuditService(control_store).list_logs('tenant')[1:], key=lambda e: e['action'])
        assert (other['action'], other['target']) == (action, 'user:' + uid) and (repeated['action'], repeated['target'], repeated['actor'], repeated['trace_id']) == ('role_changed', 'user:alice', 'op', 'tr') and repeated['details'] == {'users': ['alice'], 'role': role}
    def test_legacy_targets(self, ctx, admin, manager, control_store):
        assert manager.register_user('tenant', 'legacy:user') and admin.set_role(ctx, 'tenant', 'legacy:user', 'admin')['updated'] and admin.rotate_user_key(ctx, 'tenant', 'legacy:user')['user_key'] and admin.delete_user(ctx, 'tenant', 'legacy:user')['deleted']
        control_store.write_json(control_store.agents_path('tenant'), {'agents': {'legacy:bot': {'created_at': '2026-01-01T00:00:00Z'}}})
        assert admin.update_agent(ctx, 'tenant', 'legacy:bot', 'alice')['owner_user_id'] == 'alice'
    @pytest.mark.parametrize("method, field, target", [(m, f, t) for t in ("x" * 252, "bad\x00id") for m, f in (("rotate_user_key", "user_id"), ("update_agent", "agent_id"))])
    def test_invalid_audit_target(self, ctx, method, field, target): pytest.raises(ValueError, getattr(TenantAdminService(None, None, None), method), ctx, 'tenant', target).match(field)
    @pytest.mark.parametrize('action, replace_user', [(a, r) for a in ('user_deleted', 'role_changed', 'user_key_rotated') for r in (False, True, 'same')] + [('agent_updated', False), ('agent_updated', 'conflict'), ('user_key_rotated', 'conflict')])
    def test_concurrent_delete_audit(self, control_store, admin, manager, monkeypatch, action, replace_user, bob, pool):
        write, ctx = control_store.write_json, RequestContext('tenant', 'second', 'agent', 's', 'tr-second', role=Role.ROOT)
        (agent := action == 'agent_updated') and write(path := control_store.agents_path('tenant'), {'agents': {'legacy:bot': {'created_at': '2026-01-01T00:00:00Z'}}})
        def compete():
            if replace_user == 'conflict':
                return (admin.update_agent if agent else admin.rotate_user_key)(ctx, 'tenant', *(('legacy:bot', 'bob') if agent else ('bob',)))
            if agent:
                return ((registry := control_store.read_json(path, {}))['agents'].clear(), write(path, registry))[1]
            if replace_user:
                old = control_store.read_json(users_path := control_store.users_path('tenant'), {})['users']['bob']
                assert manager.delete_user('tenant', 'bob', audit=dict(actor='first', trace_id='tr-first'))
                if replace_user == 'same':
                    (data := control_store.read_json(users_path, {}))['users']['bob'] = dict(old, key='replacement')
                    return 'replacement' if write(users_path, data) else None
                return manager.register_user('tenant', 'bob')
            return admin.delete_user(RequestContext('tenant', 'first', 'agent', 's', 'tr-first', role=Role.ROOT), 'tenant', 'bob')['deleted']
        def write_after_competitor(path, data, **kwargs):
            monkeypatch.setattr(control_store, 'write_json', write)
            assert (result := pool.submit(compete).result())
            outcome = write(path, data, **kwargs)
            if replace_user and replace_user != 'conflict':
                assert manager.get_member_key('tenant', 'bob') == result and control_store.read_json(control_store.users_path('tenant'), {})['users']['bob']['role'] == 'user'
            return outcome
        monkeypatch.setattr(control_store, 'write_json', write_after_competitor)
        if action in ('user_deleted', 'role_changed'):
            assert admin.delete_user(ctx, 'tenant', 'bob') == {'deleted': False} if action == 'user_deleted' else admin.set_role(ctx, 'tenant', 'bob', 'admin')['updated'] is False
        else:
            pytest.raises(ValueError if replace_user == 'conflict' else FileNotFoundError, admin.update_agent if agent else admin.rotate_user_key, ctx, 'tenant', *(('legacy:bot', 'alice') if agent else ('bob',))).match('^Registry write conflict$' if replace_user == 'conflict' else '.*')
        assert sorted((e['actor'], e['trace_id'], e['result']) for e in AuditService(control_store).list_logs('tenant') if e['action'] == action) == ([('first', 'tr-first', 'success')] if action == 'user_deleted' else []) + [('second', 'tr-second', 'success' if replace_user == 'conflict' else 'not_found')]
    def test_restore_with_explicit_agent_update(self, control_store, manager, sql):
        sql("INSERT INTO cp_agents(account_id,agent_id,owner_user_id,status) VALUES ('tenant','bot','','active'),('tenant','old','','deleted')")
        (data := control_store.read_json(path := control_store.agents_path('tenant'), {}))['agents']['old'] = {'status': 'active'}
        control_store.write_json(path, data, audit=dict(action='agent_updated', target='agent:bot', details={'statuses': {}}))
        assert [e['details']['statuses'] for e in AuditService(control_store).list_logs('tenant') if e['action'] == 'agent_updated'] == [{'bot': 'active', 'old': 'active'}]
    @pytest.mark.parametrize('entity, field, values, create_status', [*((entity, field, values, status) for status in ('active', 'disabled') for entity, field, default, other in (('users', 'role', 'user', 'admin'), ('agents', 'owner_user_id', '', 'alice')) for values in ({'bob': default}, {'bob': default, 'sam': other})), ('agents', 'owner_user_id', {'bob': '', 'sam': 'alice'}, 'mixed'), *(('agents', 'owner_user_id', values, 'restored') for values in ({'bob': ''}, {'bob': '', 'sam': 'alice'})), *((entity, 'status', values, None) for entity in ('users', 'agents') for values in ({'bob': 'disabled'}, {'bob': 'disabled', 'sam': 'suspended'}, {'bob': 'deleted'}, dict.fromkeys(('bob', 'sam'), 'deleted'))), *(('users', 'role', v, None) for v in ({'bob': 'admin'}, {'bob': 'admin', 'sam': 'member'}, {'bob': 'user'})), *(('agents', 'owner_user_id', v, None) for v in ({'bob': 'alice'}, {'bob': 'alice', 'sam': ''}))])
    def test_registry_field_audit(self, control_store, manager, sql, entity, field, values, create_status, pool):
        if create_status in ('restored', 'mixed'):
            sql("INSERT INTO cp_agents(account_id,agent_id,owner_user_id,status) SELECT 'tenant',unnest(%s::text[]),'','deleted'", (list(values) if create_status == 'restored' else ['bob'],))
            create_status = 'disabled'
        (data := control_store.read_json(path := getattr(control_store, entity + '_path')('tenant'), {entity: {}}))[entity].update({uid: dict(created_at='2026-01-01T00:00:00Z', key=uid, **({'status': 'disabled' if create_status == 'disabled' else '', field: '' if uid == 'bob' else value} if create_status else {'owner_user_id': 'alice'} if field == 'owner_user_id' and uid == 'sam' else {})) for uid, value in values.items()})
        action, plural = entity[:-1] + '_created', 'statuses' if field == 'status' else field + 's'
        if not create_status:
            _, data = control_store.write_json(path, data), control_store.read_json(path, {})
            for uid, value in values.items():
                data[entity][uid].update({'description': 'updated'} if field == 'owner_user_id' else {}, **{field: value})
            action = {'role': 'role_changed', 'owner_user_id': 'agent_updated'}.get(field, entity[:-1] + ('_deleted' if values['bob'] == 'deleted' else '_status_changed'))
        details = {field: (wrong := 'active' if field == 'status' else 'user' if values['bob'] == 'admin' else 'admin'), plural: dict.fromkeys(values, wrong)}
        details.update(dict(status='active', statuses={'bob': 'active'}, **({'role': 'ADMIN'} if field == 'role' else {})) if create_status == 'disabled' else {})
        (stale := field == 'status' and values == {'bob': 'disabled'}) and (snapshot := pool.submit(control_store.read_json, path, {}).result())[entity].pop('bob')
        control_store.write_json(path, data, audit=dict(action=action, target='user:bob' if field == 'role' and len(values) == 1 else None, details=details))
        if stale:
            assert pool.submit(control_store.write_json, path, snapshot).result() is False and sql(f"SELECT status FROM cp_{entity} WHERE account_id='tenant' AND {entity[:-1]}_id='bob'") == [('disabled',)] and (all(e['action'] != entity[:-1] + '_deleted' for e in AuditService(control_store).list_logs('tenant') if e['result'] == 'success'))
        if create_status:
            assert ((row := control_store.read_json(path, {})[entity]['bob'])['status'], row[field]) == ('active', values['bob']) if create_status == 'active' else sql(f"SELECT status, {field} FROM cp_{entity} WHERE {entity[:-1]}_id='bob'") == [('disabled', values['bob'])]
            values = {uid: 'MEMBER' if uid == 'bob' else 'ADMIN' for uid in values} if create_status == 'disabled' and field == 'role' else values
        (event,), expected = [e for e in AuditService(control_store).list_logs('tenant') if e['action'] == action], {field: values['bob']} if len(values) == 1 else {plural: values}
        expected.update(({'status': create_status} if len(values) == 1 else {'statuses': dict.fromkeys(values, create_status)}) if create_status == 'disabled' else {})
        action == 'user_created' and expected.update(registered_identity_gen=dict(sql("SELECT user_id,identity_gen FROM cp_users WHERE account_id='tenant' AND user_id<>'alice'")), registered_created_at=dict.fromkeys(values, '2026-01-01T00:00:00+00:00'))
        assert event['details'] == {entity: sorted(values), **(expected if not action.endswith('_deleted') else dict(soft_delete=True, soft_deleted_users=sorted(values)) if entity == 'users' else {})}
    @pytest.mark.parametrize('order', [('bob', 'alice'), ('alice', 'bob')])
    def test_missing_batch_user(self, control_store, manager, order, bob, pool):
        assert (users := (registry := control_store.read_json(path := control_store.users_path('tenant'), {}))['users'].copy()) and pool.submit(manager.delete_user, 'tenant', 'bob').result()
        registry['users'].update({uid: dict(registry['users'].pop(uid), key='new-' + uid) for uid in order}), pytest.raises(ValueError, control_store.write_json, path, registry).match('no longer exists')
        assert control_store.read_json(path, {})['users']['alice'] == users['alice']
    @pytest.mark.parametrize('mixed', [False, True])
    def test_agent_metadata_then_owner(self, control_store, bob, sql, mixed):
        _, s1, s2 = control_store.write_json(path := control_store.agents_path('tenant'), {'agents': dict.fromkeys(('bot', 'helper'), dict(owner_user_id='alice'))}), control_store.read_json(path, {}), control_store.read_json(path, {})
        s1['agents']['bot']['description'], s1['agents']['helper']['owner_user_id'], s2['agents']['bot']['owner_user_id'] = 'desc-2', 'bob' if mixed else 'alice', 'bob'
        assert control_store.write_json(path, s1) is True and control_store.write_json(path, s2) is True and sql("SELECT owner_user_id,description FROM cp_agents WHERE account_id='tenant' AND agent_id='bot'") == [('bob', 'desc-2')]
    @pytest.mark.parametrize('entity,uid,field,value,action,independent', [('agents', 'bot', 'owner_user_id', 'bob', None, False), ('users', 'bob', 'key', 'K1', None, False), ('users', 'bob', 'role', '', None, False), ('agents', 'bot', 'owner_user_id', 'bob', 'agent_updated', False), ('users', 'bob', 'key', 'k-new', 'user_key_rotated', False), ('agents', 'bot', 'owner_user_id', 'bob', 'agent_updated', True), ('users', 'bob', 'key', 'K1', 'user_key_rotated', True)])
    def test_registry_round_trip(self, control_store, manager, bob, entity, uid, field, value, action, independent):
        _, _, reg = manager.set_role('tenant', 'bob', 'admin'), control_store.write_json(control_store.agents_path('tenant'), {'agents': {'bot': {'owner_user_id': 'alice'}}}), control_store.read_json(path := getattr(control_store, entity + '_path')('tenant'), {})
        assert action is None or control_store.write_json(path, control_store.read_json(path, {}) if independent else reg, audit=dict(action=action, target=f'{entity[:-1]}:{uid}'))
        original, row[field] = (row := reg[entity][uid])[field], value
        assert (replay := copy.deepcopy(reg)) and control_store.write_json(path, reg) is True and control_store.read_json(path, {})[entity][uid][field] == row[field] == (value or 'user')
        for change in ([{'key': 'new-key'}, {'role': '', 'key': 'k-next'}] if field == 'role' else []) + [{field: original}]:
            assert row.update(change) is None and control_store.write_json(path, reg) is True and row[field] == change.get(field, 'user')
        assert pytest.raises(ValueError, control_store.write_json, path, replay).match('Registry write conflict') and control_store.read_json(path, {})[entity][uid][field] == original
    def test_key_replay_after_rotation(self, control_store, manager, bob, monkeypatch):
        _, (reg := control_store.read_json(path := control_store.users_path('tenant'), {}))['users']['bob']['key'] = monkeypatch.setattr(control_store, '_audit_rev', MagicMock(side_effect=AssertionError('unexpected audit scan'))), 'K1'
        assert (replay := copy.deepcopy(reg)) and control_store.write_json(path, reg) and manager.get_member_key('tenant', 'bob') == 'K1'
        rotated = manager.rotate_key('tenant', 'bob')
        assert rotated and pytest.raises(ValueError, control_store.write_json, path, replay).match('Registry write conflict') and manager.get_member_key('tenant', 'bob') == rotated and [e['action'] for e in AuditService(control_store).list_logs('tenant')].count('user_key_rotated') == 2
    def test_mysql_key_audit(self, monkeypatch):
        (store := object.__new__(sql_store.SQLControlPlaneStore))._dialect, store._connection_transaction, store.bind_tenant, store._identity_audit = resolve_sql_dialect('mysql'), MagicMock(), MagicMock(), MagicMock()
        _, (cur := store._connection_transaction().__enter__().cursor().__enter__()).fetchone.side_effect, path, store._read_json = (monkeypatch.setattr('server.sql_control_plane_store.lock_space_account', MagicMock())), [(0, 0), ('secret', None, '')], store.users_path('tenant'), MagicMock(return_value={'users': {'bob': {'key': 'secret'}}})
        assert store.write_json(path, store.read_json(path, {}), audit={'action': 'user_key_rotated', 'target': 'user:bob'}) and any(call.args[0].startswith('SELECT `key`,created_at,identity_gen FROM cp_users ') for call in cur.execute.call_args_list)
    def test_identity_mutations_audited_once(self, control_store, admin, manager, bob):
        _, rev = manager.register_user('tenant', 'carol'), control_store.get_account('tenant')['authz_rev']
        (data := control_store.read_json(path := control_store.users_path('tenant'), {}))['users'].pop('carol'), data['users']['bob'].update(role='admin', key='rotated'), control_store.write_json(path, data)
        assert control_store.get_account('tenant')['authz_rev'] == rev + 1 and sorted((e['action'], e['details'].get('users')) for e in AuditService(control_store).list_logs('tenant')) == [('account_created', None), ('role_changed', ['bob']), ('user_created', ['bob']), ('user_created', ['carol']), ('user_deleted', ['carol']), ('user_key_rotated', ['bob'])]
        admin.set_role(RequestContext('tenant', 'alice', 'agent', 's', 't', role=Role.ADMIN), 'tenant', 'bob', 'member'), manager.delete_user('tenant', 'bob'), control_store.write_json(agents := control_store.agents_path('tenant'), {'agents': dict.fromkeys(('helper', 'bot'), dict(owner_user_id='alice', created_at='2026-11-14T00:00:00Z'))})
        assert [(e['target'], e['details']) for e in AuditService(control_store).list_logs('tenant') if e['action'] == 'agent_created'] == [('agents', {'agents': ['bot', 'helper'], 'owner_user_ids': {'bot': 'alice', 'helper': 'alice'}})]
        (registry := control_store.read_json(agents, {}))['agents'].clear(), control_store.write_json(agents, registry), admin.suspend_account(RequestContext('tenant', 'root', 'agent', 's', 'trace', role=Role.ROOT), 'tenant'), control_store.set_account_status('tenant', 'active'), control_store.set_account_status('tenant', 'active')
        assert sorted((e['action'], e['actor'], e['trace_id']) for e in AuditService(control_store).list_logs('tenant') if e['result'] == 'success') == sorted([(a, 'system', '') for a in 'account_created account_status_changed agent_created agent_deleted role_changed user_created user_created user_deleted user_deleted user_key_rotated'.split()] + [('account_suspended', 'root', 'trace'), ('role_changed', 'alice', 't')])
    @pytest.mark.parametrize('manager, legacy_delay_ms', [('admin', ms) for ms in (None, 0, 5)], indirect=['manager'])
    def test_bootstrap_admin_with_tied_registration(self, control_store, manager, sql, legacy_delay_ms):
        assert [(e['action'], e['actor'], e['details']) for e in AuditService(control_store).list_logs('tenant')] == [('account_created', 'system', {'admin_user_id': 'admin', 'admin_identity_gen': ANY})]
        legacy_delay_ms is not None and sql("""DELETE FROM cp_audit_logs WHERE account_id='tenant' AND action='account_created'; UPDATE cp_users SET created_at=(SELECT created_at FROM cp_accounts WHERE account_id='tenant')+ %s * interval '1 millisecond' WHERE account_id='tenant' AND user_id='admin'""", (legacy_delay_ms,))
        _, (data := control_store.read_json(path := control_store.users_path('tenant'), {}))['users']['aaron']['created_at'] = manager.register_user('tenant', 'aaron'), control_store.get_account('tenant')['created_at']
        control_store.write_json(path, data), manager.delete_user('tenant', 'admin')
        assert [e['details'] for e in AuditService(control_store).list_logs('tenant') if e['action'] == 'user_deleted'] == [{'users': ['admin'], ('registration_source_unknown' if legacy_delay_ms is not None else 'removed_bootstrap_admin'): True}]
    @pytest.mark.parametrize('legacy_mysql, deletion_order, promotion', [(True, ('bob', 'alice'), None), (True, ('alice', 'bob'), None), *((False, ('alice', 'bob'), mode) for mode in (None, 'current', 'legacy'))])
    def test_bootstrap_admin_registration_count(self, control_store, manager, sql, legacy_mysql, deletion_order, promotion):
        assert control_store.read_json(control_store.users_path('tenant'), {})['users']['alice']['created_at'] == control_store.get_account('tenant')['created_at']
        sql(AGE_ACCOUNT + ' AND %s', (legacy_mysql,)), manager.register_user('tenant', 'bob', role='user' if promotion or deletion_order[0] == 'bob' else 'admin'), sql("DELETE FROM cp_audit_logs WHERE account_id='tenant' AND action='user_created' AND %s", (promotion == 'legacy',)), promotion and manager.set_role('tenant', 'bob', 'admin')
        assert all(manager.delete_user('tenant', user) for user in deletion_order) and sql("SELECT count(*) FROM cp_users WHERE account_id='tenant'") == [(0,)] and {e['details']['users'][0]: e['details'] for e in AuditService(control_store).list_logs('tenant') if e['action'] == 'user_deleted'} == {'alice': {'users': ['alice'], 'removed_bootstrap_admin': True}, 'bob': {'users': ['bob'], **({'registration_source_unknown': True} if promotion == 'legacy' else {'removed_registrations': 1})}}
    @pytest.mark.parametrize('roles', [('user',), ('user', 'admin'), pytest.param((), id='account-backdated-one-day')])
    def test_legacy_bootstrap_role_changes(self, control_store, manager, sql, roles):
        manager.register_user('tenant', 'bob', role='admin')
        if roles:
            sql("""UPDATE cp_audit_logs SET details='{"admin_user_id":"alice"}' WHERE action='account_created'; """ + AGE_ACCOUNT)
        else:
            account['created_at'] = (datetime.fromisoformat((account := (registry := control_store.read_json(path := control_store.global_accounts_path(), {}))['accounts']['tenant'])['created_at']) - timedelta(days=1)).isoformat()
            control_store.write_json(path, registry)
        assert all(manager.set_role('tenant', 'alice', role) for role in roles) and manager.delete_user('tenant', 'alice') and sql("SELECT user_id FROM cp_users WHERE account_id='tenant'") == [('bob',)] and [e['details'] for e in AuditService(control_store).list_logs('tenant') if e['action'] == 'user_deleted'] == [{'users': ['alice'], 'removed_bootstrap_admin': True}]
    @pytest.mark.parametrize('user', ['bob', 'sam'])
    def test_mixed_registration_times(self, control_store, manager, sql, user):
        sql("DELETE FROM cp_audit_logs WHERE account_id='tenant' AND action='account_created'"), control_store.write_json(control_store.users_path('tenant'), {'users': {uid: dict(key=uid, created_at=date) for uid, date in [('bob', '2026-01-01T00:00:00Z'), ('sam', '2035-01-01T00:00:00Z')]}})
        assert sql("SELECT abs(extract(epoch FROM now()-timestamp)) < 5 FROM cp_audit_logs WHERE action='user_created'") == [(True,)]
        _, (created, deleted) = manager.delete_user('tenant', user), AuditService(control_store).list_logs('tenant')
        assert created['timestamp'] < '2030' and (created['action'], deleted['action']) == ('user_created', 'user_deleted') and deleted['details'] == {'users': [user], 'removed_registrations': 1}
    @pytest.mark.parametrize('manager, source', [('admin', mode) for mode in ('current', 'legacy', 'overwritten', 'rollback')], indirect=['manager'])
    def test_user_deletion_attribution_is_store_owned(self, manager, control_store, sql, source, bob):
        sql("DELETE FROM cp_audit_logs WHERE account_id='tenant' AND action='account_created'"), source == 'legacy' and sql("UPDATE cp_audit_logs SET details='{}' WHERE account_id='tenant' AND action='user_created'; UPDATE cp_users SET created_at=(SELECT timestamp FROM cp_audit_logs WHERE account_id='tenant' AND action='user_created') - interval '10 seconds' WHERE account_id='tenant' AND user_id='bob'")
        source == 'rollback' and (manager.delete_user('tenant', 'bob'), sql("UPDATE cp_audit_logs SET timestamp=now()+interval '1 hour' WHERE account_id='tenant' AND action='user_deleted'"), manager.register_user('tenant', 'bob'))
        source == 'overwritten' and sql("UPDATE cp_users SET identity_gen='', created_at='2020-01-01' WHERE account_id='tenant' AND user_id='bob'")
        _, _, deleted, expected = (manager.delete_user('tenant', 'bob', audit=dict(action='user_deleted', details=dict(removed_bootstrap_admin=True, removed_registrations=99, registration_source_unknown=True, reason='cleanup')))), manager.delete_user('tenant', 'admin'), [e['details'] for e in AuditService(control_store).list_logs('tenant') if e['action'] == 'user_deleted'], {'registration_source_unknown': True} if source == 'overwritten' else {'removed_registrations': 1}
        assert {'users': ['bob'], **expected, 'reason': 'cleanup'} in deleted and {'users': ['admin'], 'removed_bootstrap_admin': True} in deleted
    @pytest.mark.parametrize('manager, change_created_at, suspend', [('admin', False, False), ('admin', True, False), ('admin', True, True)], indirect=['manager'])
    def test_legacy_user_after_pre_upgrade_admin_deletion(self, manager, control_store, sql, change_created_at, suspend, bob):
        sql("DELETE FROM cp_audit_logs WHERE account_id='tenant' AND action='account_created'"), manager.delete_user('tenant', 'admin'), sql("DELETE FROM cp_audit_logs WHERE account_id='tenant'; " + AGE_ACCOUNT)
        if change_created_at:
            (registry := control_store.read_json(path := control_store.global_accounts_path(), {}))['accounts']['tenant'].update(created_at='2035-01-01T00:00:00Z', status='suspended' if suspend else 'active'), control_store.write_json(path, registry, audit=dict(action='account_suspended', actor='operator', trace_id='tr-status') if suspend else None)
            if suspend:
                assert sorted((e['action'], e['details'], e['actor'], e['trace_id']) for e in AuditService(control_store).list_logs('tenant')) == [('account_status_changed', {'status': 'suspended', 'authz_rev': control_store.get_account('tenant')['authz_rev']}, 'operator', 'tr-status'), ('account_updated', {'fields': ['created_at']}, 'operator', 'tr-status')]
                control_store.set_account_status('tenant', 'active')
        assert manager.delete_user('tenant', 'bob') and [e['details'] for e in AuditService(control_store).list_logs('tenant') if e['action'] == 'user_deleted'] == [{'users': ['bob'], 'registration_source_unknown': True}]
    @pytest.mark.parametrize('ids, gap_ms', [(('bob',), 86_400_000), (('bob', 'sam'), 86_400_000), (('bob',), 1), (('bob',), -1), pytest.param(('bob',), 0, id='same-created-at-empty-generation')])
    def test_reused_user_ids(self, control_store, manager, sql, ids, gap_ms):
        control_store.write_json(path := control_store.users_path('tenant'), {'users': {uid: dict(key=uid, created_at='2026-01-01T00:00:00Z') for uid in ids}}), sql("DELETE FROM cp_audit_logs WHERE account_id='tenant' AND action='account_created'; DELETE FROM cp_users WHERE account_id='tenant' AND user_id<>'alice'")
        for uid in ids:
            sql("INSERT INTO cp_users(account_id,user_id,key,identity_gen,created_at) VALUES ('tenant',%s,%s,'',COALESCE(%s::timestamptz,now()))", (uid, 'new-' + uid, '2026-01-01T00:00:00Z' if gap_ms == 0 else None))
        _, registry = (sql("UPDATE cp_audit_logs SET timestamp=(SELECT created_at FROM cp_users WHERE account_id='tenant' AND user_id='bob') - %s * interval '1 millisecond' WHERE account_id='tenant' AND action='user_created'", (gap_ms,))), control_store.read_json(path, {})
        assert all(registry['users'].pop(uid) for uid in ids) and control_store.write_json(path, registry) and AuditService(control_store).list_logs('tenant')[-1]['details'] == {'users': list(ids), 'registration_source_unknown': True}
    @pytest.mark.parametrize('skew', [False, True])
    def test_bootstrap_id_after_removal(self, control_store, manager, sql, skew):
        def remove_alice(): return manager.delete_user('tenant', 'alice') and AuditService(control_store).list_logs('tenant')[-1]['details']
        assert manager.register_user('tenant', 'bob', role='admin') and remove_alice() == {'users': ['alice'], 'removed_bootstrap_admin': True}
        manager.register_user('tenant', 'alice', role='user'), sql("UPDATE cp_audit_logs SET timestamp=(SELECT timestamp FROM cp_audit_logs WHERE account_id='tenant' AND action='account_created') - interval '1 day' WHERE account_id='tenant' AND action='user_created' AND target='user:alice' AND %s", (skew,))
        (data := control_store.read_json(path := control_store.users_path('tenant'), {}))['users']['alice']['created_at'] = control_store.get_account('tenant')['created_at']
        assert control_store.write_json(path, data) and remove_alice() == {'users': ['alice'], 'removed_registrations': 1}
        sql("INSERT INTO cp_users(account_id,user_id,role,key,created_at) SELECT account_id,'alice','user','manual',created_at FROM cp_accounts WHERE account_id='tenant'")
        assert remove_alice() == {'users': ['alice'], 'registration_source_unknown': True}
    @pytest.mark.parametrize('uid', ['alice', 'bob'])
    def test_reused_bootstrap_id(self, control_store, manager, sql, uid, bob):
        sql("UPDATE cp_users SET identity_gen='replacement' WHERE account_id='tenant' AND user_id=%s", (uid,)), manager.delete_user('tenant', uid)
        assert [e['details'] for e in AuditService(control_store).list_logs('tenant') if e['action'] == 'user_deleted'] == [{'users': [uid], 'registration_source_unknown': True}]
    @pytest.mark.parametrize('ids, extra', [(ids, extra) for extra in ({}, {'statuses': {'first': 'disabled'}}) for ids in (('first',), ('first', 'second'))])
    def test_registry_explicit_batch_account_audit(self, control_store, sql, ids, extra):
        control_store.write_json(control_store.global_accounts_path(), {'accounts': {uid: {'created_at': '2026-01-01T00:00:00Z'} for uid in ids}}, audit=dict(action='account_created', actor='operator', trace_id='tr-1', details={'batch': 1, 'admin_user_id': 'unverified', 'authz_rev': 99, **extra}))
        assert all((e['action'], e['actor'], e['trace_id'], e['target'], e['details']) == ('account_created', 'operator', 'tr-1', f'account:{uid}', {'batch': 1, **({'status': 'active'} if extra else {})}) for uid, (e,) in ((i, AuditService(control_store).list_logs(i)) for i in ids)) and sql("SELECT COUNT(*) FROM cp_audit_logs WHERE account_id=''") == [(0,)]
    def test_admin_account_creation_audit(self, control_store):
        control_store.create_account_with_admin('tenant', 'alice', 'key', audit=dict(action='account_created', details={'authz_rev': 99}))
        assert [(e['action'], e['details']) for e in AuditService(control_store).list_logs('tenant')] == [('account_created', {'admin_user_id': 'alice', 'admin_identity_gen': ANY})]
    def test_plain_account_copy_after_reread(self, control_store, manager):
        old_copy, _ = json.loads(json.dumps(control_store.read_json(path := control_store.global_accounts_path(), {}))), manager.create_account('other', 'bob')
        assert set((latest := control_store.read_json(path, {}))['accounts']) == {'tenant', 'other'}
        revision, _, latest['accounts'] = control_store.get_account('other')['authz_rev'], control_store.write_json(path, old_copy), old_copy['accounts']
        assert control_store.write_json(path, latest) is False and ((other := control_store.get_account('other'))['status'], other['authz_rev']) == ('active', revision) and [e['action'] for e in AuditService(control_store).list_logs('other')] == ['account_created']
    def test_default_account_status_reuse(self, control_store):
        (registry := control_store.read_json(path := control_store.global_accounts_path(), {'accounts': {}}))['accounts']['other'] = {}
        assert control_store.write_json(path, registry) and registry['accounts']['other']['created_at'] == control_store.get_account('other')['created_at']
        assert all(control_store.write_json(path, registry) for registry['accounts']['other']['created_at'], registry['accounts']['other']['status'] in [('2026-01-01T00:00:00Z', status) for status in ('suspended', 'active', 'suspended')])
        assert (control_store.get_account('other')['status'], AuditService(control_store).list_logs('other')[-1]['action']) == ('suspended', 'account_status_changed')
    @pytest.mark.parametrize('fresh_restore', [False, True])
    def test_deleted_account_replay(self, control_store, fresh_restore):
        empty, _ = control_store.read_json(path := control_store.global_accounts_path(), {'accounts': {}}), APIKeyManager(control_store).create_account('other', 'bob')
        old_copy, _ = json.loads(json.dumps(stale := control_store.read_json(path, {}))), (removal := control_store.read_json(path, {}))['accounts'].pop('other')
        assert control_store.write_json(path, removal)
        stale_deleted, corrected = json.loads(json.dumps(fresh := control_store.read_json(path, {}))), '2035-01-01T00:00:00+00:00'
        fresh['accounts']['other']['created_at'], empty['accounts']['other'], stale['accounts']['other']['status'] = corrected, old_copy['accounts']['other'], 'suspended'
        (concurrent := control_store.read_json(path, {}))['accounts']['other']['created_at'] = '2036-01-01T00:00:00Z'
        assert control_store.write_json(path, fresh)
        for replay in (concurrent, stale_deleted, {'accounts': {'other': {'status': 'deleted'}}}, old_copy, empty, stale):
            assert pytest.raises(ValueError, control_store.write_json, path, replay).match("Registry write conflict") if replay is concurrent else control_store.write_json(path, replay) is False
            assert (other := control_store.get_account('other'))['status'] == 'deleted' and other['created_at'] == corrected and sum(e['action'] == 'account_updated' for e in AuditService(control_store).list_logs('other')) == 1
        assert control_store.write_json(path, old_copy, audit=dict(action='account_created', target='account:tenant')) is False
        deleted, (restore := control_store.read_json(path, {}) if fresh_restore else old_copy)['accounts']['other']['status'] = control_store.read_json(path, {}), 'active'
        assert control_store.write_json(path, restore, audit=dict(action='account_status_changed', target='account:other')) and control_store.get_account('other')['created_at'] == corrected
        rev, logs = control_store.get_account('other')['authz_rev'], AuditService(control_store).list_logs('other')
        assert control_store.write_json(path, stale) is False and stale['accounts'].pop('other') and control_store.write_json(path, stale) is False and deleted['accounts'].pop('other')['status'] == 'deleted' and control_store.write_json(path, deleted) is False
        assert ((other := control_store.get_account('other'))['status'], other['authz_rev']) == ('active', rev) and AuditService(control_store).list_logs('other') == logs
    @pytest.mark.parametrize('restore, mixed', [(False, False), (True, False), (False, True)])
    def test_account_removal_and_restoration(self, control_store, manager, restore, mixed):
        original, rev = control_store.read_json(path := control_store.global_accounts_path(), {}), control_store.get_account('tenant')['authz_rev'] + 1
        if mixed:
            _, rev_other, logs = manager.create_account('other', 'bob'), control_store.set_account_status('other', 'deleted')['authz_rev'], AuditService(control_store).list_logs('other')
        for attempt in range(1 if restore else 2):
            assert (removal := control_store.read_json(path, {}))['accounts'].clear() is None and control_store.write_json(path, removal) is (attempt == 0)
            if mixed:
                assert ((other := control_store.get_account('other'))['status'], other['authz_rev']) == ('deleted', rev_other) and AuditService(control_store).list_logs('other') == logs
            assert ((account := control_store.get_account('tenant'))['status'], account['authz_rev']) == ('deleted', rev)
            latest, (created, event) = control_store.read_json(path, {}), AuditService(control_store).list_logs('tenant')
            assert created['action'] == 'account_created' and (event['action'], event['details']) == ('account_status_changed', {'status': 'deleted', 'authz_rev': rev})
        if restore:
            latest["accounts"].update(original["accounts"]), control_store.write_json(path, latest)
            assert ((account := control_store.get_account('tenant'))['status'], account['authz_rev']) == ('active', rev + 1) and (sorted(e['details']['status'] for e in AuditService(control_store).list_logs('tenant') if e['action'] == 'account_status_changed') == ['active', 'deleted'])
