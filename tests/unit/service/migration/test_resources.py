from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from service.migration.package import PackageError
from service.migration.resources import agfs_business_roots, sql_business_tables, vector_backup
from service.migration.storage import AGFSStorage, SQLStorage
from tests.unit.service.migration.test_engine import Files, config
from tests.unit.service.migration.test_vector_backup import record


def test_agfs_scope_keeps_control_plane_and_covers_new_accounts():
    files = Files()
    for path in ('/local/accounts/acme/_system', '/local/accounts/acme/users', '/local/accounts/old/_system'):
        files.mkdir(path)
    source = SimpleNamespace(records=lambda kind: [{'account_id': 'new'}] if kind == 'nodes' else [])
    roots = agfs_business_roots(AGFSStorage(config(), files), source)
    assert '/local/accounts/new/users' in roots
    assert '/local/accounts/new/agents' in roots
    assert '/local/accounts/old/sessions' in roots
    assert '/local/.ogmemory/trace-store' in roots
    assert all('/_system' not in root and not root.endswith('/accounts') for root in roots)
    assert all(not other.startswith(root + '/') for root in roots for other in roots if other != root)


def test_sql_scope_excludes_credentials_audit_and_other_app_tables():
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.__iter__.return_value = iter((name,) for name in [
        'context_nodes', 'relation_edges', 'outbox_events', 'session_archives', 'edge_projection_jobs',
        'cp_accounts', 'cp_users', 'cp_agents', 'cp_audit_logs', 'another_application', 'trace_events'])
    tables = sql_business_tables(conn)
    assert 'trace_events' in tables
    assert not any(name.startswith('cp_') for name in tables)
    assert 'another_application' not in tables


@pytest.mark.parametrize("empty", [False, True])
def test_logical_migration_rejects_feedback_data(empty):
    from service.migration.resources import FEEDBACK_TABLES

    adapter = SQLStorage.__new__(SQLStorage)
    adapter.cfg, adapter.conn = SimpleNamespace(scene_enabled=False), MagicMock()
    cursor = adapter.conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (1,)
    for table in FEEDBACK_TABLES:
        cursor.__iter__.return_value = [(table,)]
        with pytest.raises(PackageError, match=f"unsupported business data: {table}"):
            adapter.check(empty=empty)


def test_recreated_chroma_collection_is_rejected_before_restore(tmp_path):
    pytest.importorskip('chromadb')
    from providers.vector_index.chroma_index import ChromaVectorIndex

    vector = ChromaVectorIndex(collection_name='resource-test', persist_directory=str(tmp_path / 'chroma'), dimension=3)
    vector.upsert([record()])
    backup = vector_backup(vector)
    manifest = backup.capture(tmp_path / 'backup.sqlite')
    original = vector.migration_identity()
    vector._client.delete_collection('resource-test')
    replacement = ChromaVectorIndex(collection_name='resource-test', persist_directory=str(tmp_path / 'chroma'), dimension=3)
    old_record = record()
    new_record = replace(old_record, text='replacement collection',
                         metadata={**old_record.metadata, '_embedding': [0., 1., 0.]})
    replacement.upsert([new_record])
    before = replacement.get_record(new_record.id)
    assert before.text == new_record.text and before.metadata['_embedding'] == [0., 1., 0.]
    assert vector.migration_identity()['collection_id'] != original['collection_id']
    with pytest.raises(PackageError, match='target differs'):
        backup.restore(tmp_path / 'backup.sqlite', manifest)
    assert list(replacement.iter_records()) == [before]


def test_agfs_recovery_removes_new_business_but_preserves_identity_files(tmp_path):
    from service.migration.tree_backup import AGFSTreeBackup
    from tests.unit.service.migration.test_tree_backup import LocalClient

    client = LocalClient(tmp_path / 'files')
    client.path('/local/accounts/acme/users/alice').mkdir(parents=True)
    client.path('/local/accounts/acme/_system').mkdir()
    client.write('/local/accounts/acme/users/alice/memory', b'original')
    client.write('/local/accounts/acme/_system/users.json', b'credentials')
    adapter = AGFSStorage(config(), client)
    source = SimpleNamespace(records=lambda kind: [{'account_id': 'new'}] if kind == 'nodes' else [])
    roots = agfs_business_roots(adapter, source)
    backup = AGFSTreeBackup(client, roots, lambda: {'roots': roots})
    manifest = backup.capture(tmp_path / 'backup')
    client.write('/local/accounts/acme/users/alice/memory', b'changed')
    client.path('/local/accounts/new/users').mkdir(parents=True)
    client.write('/local/accounts/new/users/imported', b'imported')
    backup.restore(tmp_path / 'backup', manifest)
    assert client.read('/local/accounts/acme/users/alice/memory') == b'original'
    assert client.read('/local/accounts/acme/_system/users.json') == b'credentials'
    assert not client.path('/local/accounts/new/users').exists()


def test_native_binding_tracks_mount_config_without_exposing_secrets(tmp_path):
    from providers.unified_config import OgMemConfig
    from service.migration.bundle import configuration_binding

    path = tmp_path / 'native.yaml'
    path.write_text('secret: first')
    cfg = OgMemConfig(agfs_transport='native', agfs_native_config=str(path))
    first = configuration_binding(cfg, None)
    assert 'secret' not in str(first)
    path.write_text('secret: changed')
    assert configuration_binding(cfg, None) != first


def test_sql_backup_scope_includes_space_business_and_runtime_tables():
    from service.migration.resources import SQL_BUSINESS_TABLES

    assert {'spaces', 'space_members', 'space_source_bindings', 'space_rules',
            'space_rule_revisions', 'space_rule_runtime', 'space_items',
            'space_item_sources', 'space_read_acl', 'space_jobs', 'space_requests'} <= SQL_BUSINESS_TABLES
    assert 'cp_users' not in SQL_BUSINESS_TABLES


def test_agfs_recovery_scope_includes_shared_content():
    files = Files()
    files.mkdir('/local/accounts/acme/.space-content')
    source = SimpleNamespace(records=lambda kind: [])
    roots = agfs_business_roots(AGFSStorage(config(), files), source)
    assert '/local/accounts/acme/.space-content' in roots


def test_sql_chroma_binding_ignores_inactive_resource_locators(tmp_path):
    import json

    from providers.unified_config import OgMemConfig
    from service.migration.bundle import configuration_binding
    from service.migration.recovery import RecoveryImport

    cfg = OgMemConfig(storage_backend='sql', vector_db_type='chroma', agfs_transport='native',
                      agfs_native_config=str(tmp_path / 'missing.yaml'), sql_connection_string='dbname=target')
    cfg.opengauss_connection_string = 'unused invalid DSN'
    binding = configuration_binding(cfg, None)
    importer = RecoveryImport(None, tmp_path, {}, resource_binding=binding, quiesce=None, refresh=None)
    legacy = {k: v for k, v in binding.items() if k != 'scope_version'}
    legacy['agfs_native'] = {'config_sha256': 'unused'}
    assert importer._matches_binding(json.dumps([legacy, None]))
    legacy['sql'] = {'dbname': 'other'}
    assert not importer._matches_binding(json.dumps([legacy, None]))


def test_registered_vector_controls_scope_and_resource_binding_without_opening_it(monkeypatch):
    from providers.unified_config import OgMemConfig
    from providers.vector_index import factory
    from service.migration.bundle import configuration_binding
    from service.migration.description import validate_migration_scope
    from tests.unit.service.migration.test_migration_scope import source_environment

    monkeypatch.setattr(factory, '_PROVIDERS', dict(factory._PROVIDERS))
    cfg = OgMemConfig(storage_backend='sql', sql_dialect='opengauss', sql_connection_string='host=storage dbname=test')
    cfg.vector_db_type = 'registered-test'
    source = source_environment()
    manifest = {'source_environment': source}
    with pytest.raises(PackageError):
        validate_migration_scope(manifest, cfg)
    factory.register_vector_provider(cfg.vector_db_type, lambda _: pytest.fail('opened during scope check'),
                                     migration_binding=lambda _: {'test_resource': 'instance-a'})
    validate_migration_scope(manifest, cfg)
    assert configuration_binding(cfg, None)['test_resource'] == 'instance-a'
    source['vector_storage']['backend'] = cfg.vector_db_type
    cfg.vector_db_type = 'milvus'
    validate_migration_scope(manifest, cfg)


@pytest.mark.parametrize("backend, fields", [
    ("chroma", {"chroma_collection_name": "docs"}),
    ("faiss", {}),
    ("milvus", {"milvus_collection_name": "docs", "milvus_db_name": "test",
                "milvus": {"scheme": "https", "host": "example.test", "port": 123, "path": ""}}),
    ("opengauss", {"opengauss_table_name": "docs", "vector_db_dialect": "postgresql",
                   "vector_sql": {"host": "localhost", "hostaddr": None, "port": None,
                                  "dbname": "test", "service": None}}),
])
def test_builtin_vector_locators_preserve_persisted_field_names(backend, fields, tmp_path):
    from providers.unified_config import OgMemConfig
    from providers.vector_index.factory import vector_migration_binding

    cfg = OgMemConfig()
    cfg.chroma_collection_name, cfg.chroma_persist_directory = "docs", str(tmp_path / "store")
    cfg.faiss_persist_directory = str(tmp_path / "faiss")
    if backend == "chroma":
        fields = {**fields, "chroma_directory": str((tmp_path / "store").resolve())}
    elif backend == "faiss":
        fields = {"faiss_directory": str((tmp_path / "faiss").resolve())}
    cfg.milvus_collection_name, cfg.milvus_db_name = "docs", "test"
    cfg.milvus_uri = "https://alice:secret@example.test:123"
    cfg.opengauss_table_name, cfg.vector_db_dialect = "docs", "postgresql"
    cfg.opengauss_connection_string = "host=localhost dbname=test user=alice password=secret"
    assert vector_migration_binding(backend)(cfg) == fields


@pytest.mark.parametrize('attachments', ['state', 'state/vectors', 'state/vectors/attachments'])
def test_faiss_index_must_be_disjoint_from_restored_attachments(tmp_path, attachments):
    from providers.unified_config import OgMemConfig
    from service.migration.instance import InstanceMigration

    cfg = OgMemConfig(vector_db_type=' FaIsS ', faiss_persist_directory=str(tmp_path / 'state' / 'vectors'))
    participant = SimpleNamespace(store=SimpleNamespace(workspace=tmp_path / 'control'))
    service = SimpleNamespace(_cfg=cfg, _migration_participant=participant)
    migration = InstanceMigration(service, asset_root=tmp_path / attachments)
    with pytest.raises(PackageError, match='attachment directory overlaps FAISS storage'):
        migration.preview(tmp_path / 'unopened.tar.gz')


def test_shared_agfs_binding_tracks_catalog_database_and_registered_vector(tmp_path):
    from providers.unified_config import OgMemConfig
    from service.migration.bundle import configuration_binding

    cfg = OgMemConfig(storage_backend="agfs", agfs_transport="http", shared_spaces_enabled=True,
                      role_control_enabled=True, root_api_key="test-root",
                      graph_backend="none", sql_connection_string="dbname=spaces", sql_dialect="postgresql",
                      vector_db_type=" ChRoMa ", chroma_persist_directory=str(tmp_path / "vectors"))
    binding = configuration_binding(cfg, None)
    assert binding["sql"]["dbname"] == "spaces"
    assert binding["sql_dialect"] == "postgresql"
    assert binding["chroma_directory"] == str((tmp_path / "vectors").resolve())
    cfg.sql_connection_string = "dbname=other"
    assert configuration_binding(cfg, None)["sql"] != binding["sql"]
