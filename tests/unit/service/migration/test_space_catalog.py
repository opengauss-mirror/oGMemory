import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from service.migration.package import PackageError
from service.migration.space_catalog import COLUMNS, normalize
from service.migration.space_inventory import SpaceInventory
from service.migration.space_selection import select_spaces


def space(**changes):
    return dict(account_id='acme', space_id='team', name='Team', owner_user_id='alice',
                state='ACTIVE', authz_rev=1, created_at='2026-01-01T00:00:00+00:00',
                updated_at='2026-01-01T00:00:00+00:00', deleted_at=None, **changes)


def entry(table, row):
    return {'table': table, 'row': row}


@pytest.mark.parametrize('archived', [True, False, None])
def test_item_repair_flag_survives_restore(tmp_path, archived):
    now = space()['created_at']
    item = dict(account_id='acme', space_id='team', topic_key='pool', evidence_fingerprint='abc',
                item_id='item', rule_id='rule', rule_rev=1, uri='ctx://acme/item', kind='experience',
                state='ARCHIVED', acl_mode='inherit', acl_origin='rule', quality_score=1,
                last_used_at=None, expires_at=now, purge_after=None, policy_snapshot={'repair_archived': True},
                superseded_by=None, created_at=now, updated_at=now, checked_rule_rev=None, repair_archived=archived)
    if archived is None:
        item.pop('repair_archived')
    inv = SpaceInventory(tmp_path / 'space.db', [entry('spaces', space()), entry('space_items', item)])
    try:
        if archived is None:
            check_legacy_selection(inv)
        [restored] = inv.restored_rows('space_items')
        assert restored['repair_archived'] is bool(archived)
    finally:
        inv.close()


def check_legacy_selection(inv):
    adapter = MagicMock(backend='sql')
    adapter.dialect.name = 'opengauss'
    cur = adapter.conn.cursor.return_value.__enter__.return_value
    fields = {table: [[col, 'text', None, 'NO'] for col in sorted(cols) if col != 'repair_archived']
              for table, cols in COLUMNS.items()}
    legacy = hashlib.sha256(json.dumps(list(fields.items())).encode()).hexdigest()
    fields['space_items'].append(['repair_archived', 'boolean', None, 'NO'])
    cur.__iter__.side_effect = lambda: iter(fields[cur.execute.call_args.args[1][0]])
    existing = SimpleNamespace(has_records=lambda: False)

    def select(digest):
        source = {'database_type': 'opengauss', 'schema_sha256': digest}
        return select_spaces({'source_backend': 'sql', 'shared_spaces': source}, inv,
                             SimpleNamespace(shared_spaces_enabled=True), adapter, existing, None)

    assert select(legacy)['action'] == 'import'
    assert select('0' * 64)['reason'] == 'shared_schema_differs'


def test_space_snapshot_normalizes_dates_without_mutating_source():
    row = space()
    row['created_at'] = datetime(2026, 1, 1, tzinfo=UTC)
    result = normalize('spaces', row)
    assert result['created_at'] == '2026-01-01T00:00:00+00:00'
    assert isinstance(row['created_at'], datetime)


@pytest.mark.parametrize('change', [
    {'password': 'must not be copied'}, {'name': 'a\0b'}, {'state': 'UNKNOWN'},
    {'authz_rev': True}, {'authz_rev': 0}, {'created_at': None}, {'space_id': ''},
])
def test_invalid_space_values_are_rejected(change):
    with pytest.raises(PackageError):
        normalize('spaces', {**space(), **change})


@pytest.mark.parametrize('table', ['cp_users', 'space_jobs', 'spaces;DROP TABLE cp_users', []])
def test_only_business_catalog_tables_are_accepted(table):
    with pytest.raises(PackageError):
        normalize(table, space())


def test_duplicate_spaces_are_rejected(tmp_path):
    with pytest.raises(PackageError, match='duplicate'):
        SpaceInventory(tmp_path / 'space.db', [entry('spaces', space())] * 2)


def test_orphan_member_is_rejected_before_restore(tmp_path):
    member = dict(account_id='acme', space_id='missing', principal='user:alice',
                  user_id='alice', agent_id=None, role='member',
                  created_at=space()['created_at'], updated_at=space()['updated_at'])
    inv = SpaceInventory(tmp_path / 'space.db', [entry('space_members', member)])
    try:
        with pytest.raises(PackageError, match='missing shared-space dependency'):
            inv.validate_dependencies(SimpleNamespace(db=None))
    finally:
        inv.close()


def test_complete_empty_space_is_valid_and_repeatably_readable(tmp_path):
    inv = SpaceInventory(tmp_path / 'space.db', [entry('spaces', space())])
    try:
        inv.validate_dependencies(SimpleNamespace(db=None))
        assert inv.count() == 1
        assert list(inv.records('spaces')) == [entry('spaces', space())]
        assert list(inv.records('spaces')) == list(inv.records('spaces'))
    finally:
        inv.close()


def test_shared_node_uri_is_bound_to_its_account_and_space(tmp_path):
    from tests.unit.service.migration.test_engine import node

    record = dict(node(), uri='ctx://acme/spaces/team/memories/preferences/editor', owner_space='space:team')
    inv = SpaceInventory(tmp_path / 'valid.db', nodes=[record])
    try:
        assert next(inv.records('space_nodes'))['uri'] == record['uri']
    finally:
        inv.close()
    with pytest.raises(PackageError, match='owner'):
        SpaceInventory(tmp_path / 'wrong-owner.db', nodes=[dict(record, owner_space='space:other')])


def test_unconfirmed_shared_body_move_stays_pending_after_readback_not_found(tmp_path):
    from unittest.mock import Mock

    from pyagfs.exceptions import AGFSClientError

    from fs.agfs_adapter.client import confirmed_rejection
    from service.migration.executor import ExecutorStore
    from service.migration.shared_storage import SharedStorage

    gate = ExecutorStore(tmp_path / 'gate.db', 'target')
    gate.enter('task', mode='import')
    gate.start_import('task', 'binding')
    gate.set_outcome('task', 'modifying')
    files = Mock()
    files.client.mv.side_effect = AGFSClientError('response lost')
    files._read.side_effect = AGFSClientError('not found')

    def stat_directory(method, path):
        assert method == 'stat'
        if path.startswith('/local/tenant/accounts/acme/.space-content/'):
            raise AGFSClientError('not found')
        return {'isDir': True}

    files._call.side_effect = stat_directory
    storage = SharedStorage.__new__(SharedStorage)
    storage.files = files
    storage.prefix = '/local/tenant'
    storage.agfs_write_scope = lambda: gate.mutation('task', component='agfs-body', settled=confirmed_rejection)
    record = {'uri': 'ctx://acme/users/alice/memories/preferences/editor', 'content': 'body',
              'abstract': '', 'overview': '', 'owner_space': 'user:alice', 'metadata': {}}
    with pytest.raises(AGFSClientError, match='not found'):
        list(storage._stage([record]))
    files.client.ls.assert_not_called()
    paths = [call.args[1] for call in files._call.call_args_list]
    assert paths[:-1] == ['/local/tenant', '/local/tenant/accounts', '/local/tenant/accounts/acme',
                          '/local/tenant/accounts/acme/.space-content']
    files.client.mkdir.assert_called_once_with(paths[-1])
    assert files.client.mv.call_count == 1 and files._read.call_count == 2
    with pytest.raises(TimeoutError):
        gate.wait_drained('task', 0)


def test_agfs_directory_probe_preserves_confirmed_access_denial():
    from unittest.mock import Mock

    from fs.agfs_adapter.client import NativeAGFSHTTPError, ensure_agfs_directory

    client = Mock()
    client.stat.side_effect = NativeAGFSHTTPError('resource not found or forbidden', status_code=403)
    with pytest.raises(NativeAGFSHTTPError) as denied:
        ensure_agfs_directory(client, '/local/tenant', existing_root='/local', stat=client.stat)
    assert denied.value.status_code == 403
    client.mkdir.assert_not_called()


def test_all_importable_space_tables_have_sql_rollback_coverage():
    from service.migration.resources import SQL_BUSINESS_TABLES
    from service.migration.space_catalog import COLUMNS

    assert COLUMNS.keys() <= SQL_BUSINESS_TABLES


def test_restoring_an_active_rule_only_pauses_its_current_revision(tmp_path):
    from contextlib import closing

    from server.space_rules import digest

    common = dict(account_id='acme', space_id='team', rule_id='r', name='Rule',
                  state='ACTIVE', created_at=space()['created_at'], updated_at=space()['updated_at'])
    rule = dict(common, rule_rev=2, deleted_at=None)
    revisions = [dict(common, rule_rev=n, spec={}, spec_hash=digest({})) for n in (1, 2)]
    catalog = [entry('space_rules', rule), *(entry('space_rule_revisions', row) for row in revisions)]
    with closing(SpaceInventory(tmp_path / 'catalog.db', catalog)) as inv:
        assert next(inv.restored_rows('space_rules'))['state'] == 'PAUSED'
        assert [(r['rule_rev'], r['state']) for r in inv.restored_rows('space_rule_revisions')] == [
            (1, 'ACTIVE'), (2, 'PAUSED')]
        assert list(inv.rows('space_rule_revisions')) == revisions
