"""Source transitions are checked before target access, for preview and import."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from service.migration.description import validate_migration_scope
from service.migration.engine import MigrationService
from service.migration.package import DATASETS, PackageError, write_package


def source_environment():
    return {
        'embedding': {'provider': 'mock', 'model': 'old-model', 'dimension': 3, 'model_version': None},
        'content_storage': {'backend': 'sql', 'database_type': 'opengauss', 'database_version': '6'},
        'vector_storage': {'backend': 'opengauss'},
    }


def target_config():
    return SimpleNamespace(storage_backend='sql', sql_dialect='opengauss',
                           vector_db_type='opengauss', embedding_provider='st',
                           st_model='new-model', opengauss_dimension=384)


def test_same_storage_allows_model_and_dimension_changes():
    source = source_environment()
    before = deepcopy(source)
    cfg = target_config()
    validate_migration_scope({'source_environment': source, 'source_backend': 'sql'}, cfg)
    assert source == before and cfg.st_model == 'new-model'


@pytest.mark.parametrize('change', ['content', 'unsupported_vector', 'missing', 'unknown_database', 'unknown_vector', 'memorybot'])
@pytest.mark.parametrize('operation', ['preview', 'merge'])
def test_unsupported_source_rejected_before_target_access(tmp_path, change, operation):
    source = source_environment()
    if change == 'content':
        source['content_storage'].update(backend='agfs', database_type=None)
    elif change == 'unknown_database':
        source['content_storage']['database_type'] = None
    elif change in {'unsupported_vector', 'unknown_vector'}:
        source['vector_storage']['backend'] = 'unknown' if change == 'unsupported_vector' else None
    path = tmp_path / 'source.tar.gz'
    write_package(path, {kind: [] for kind in DATASETS},
                  source_backend=source['content_storage']['backend'], source_version='test',
                  source_environment=None if change == 'missing' else source)
    def forbidden(*args, **kwargs):
        pytest.fail('unsupported source reached target resources or backup')
    cfg = target_config()
    cfg.memorybot_enabled = change == 'memorybot'
    migration = MigrationService(cfg, adapter_factory=forbidden, index_factory=forbidden)
    with pytest.raises(PackageError, match='MemoryBot is enabled' if cfg.memorybot_enabled else '同源迁移'):
        if operation == 'preview':
            migration.preview(path)
        else:
            migration.merge(path, task='rejected', recovery_factory=forbidden, llm=None)


def test_export_with_memorybot_enabled_does_not_enter_snapshot(tmp_path, monkeypatch):
    from providers.unified_config import OgMemConfig

    monkeypatch.delenv("OGMEM_BOT_ENABLED", raising=False)
    path = tmp_path / "ogmemory.yaml"
    path.write_text("bot:\n  enabled: true\n", encoding="utf-8")

    def forbidden():
        pytest.fail("unsupported export entered the snapshot")

    migration = MigrationService(OgMemConfig.load(str(path)), snapshot_scope=forbidden)
    with pytest.raises(PackageError, match="MemoryBot is enabled"):
        migration.export(tmp_path / "source.tar.gz")


@pytest.mark.parametrize('operation', ['preview', 'merge'])
def test_online_import_rejects_sqlite_lexical_projection_before_target_access(tmp_path, operation):
    path = tmp_path / 'source.tar.gz'
    write_package(path, {kind: [] for kind in DATASETS}, source_backend='sql',
                  source_version='test', source_environment=source_environment())
    cfg = target_config()
    cfg.retrieval_uses_lexical_projection = True
    cfg.retrieval_lexical_provider = 'sqlite_fts'

    def forbidden(*args, **kwargs):
        pytest.fail('unsupported lexical projection reached target resources or backup')

    migration = MigrationService(cfg, adapter_factory=forbidden, index_factory=forbidden)
    with pytest.raises(PackageError, match='SQLite lexical projection'):
        if operation == 'preview':
            migration.preview(path)
        else:
            migration.merge(path, task='rejected', recovery_factory=forbidden, llm=None)


@pytest.mark.parametrize('detected', ['opengauss', 'postgresql'])
def test_auto_database_type_is_resolved_before_comparison(monkeypatch, detected):
    cfg = target_config()
    cfg.sql_dialect = 'auto'
    cfg.sql_connection_string = 'isolated-test'
    calls = []
    def resolve(value, connection):
        calls.append((value, connection))
        return SimpleNamespace(name=detected)
    monkeypatch.setattr('fs.sql_adapter.pool.resolve_connection_dialect', resolve)
    manifest = {'source_backend': 'sql', 'source_environment': source_environment()}
    validate_migration_scope(manifest, cfg)
    assert calls == [('auto', 'isolated-test')]



@pytest.mark.parametrize("backend", ["agfs", "sql"])
def test_shared_space_instance_rejected_before_opening_storage(backend):
    from types import SimpleNamespace
    from service.migration.storage import storage
    from service.migration.package import PackageError
    with pytest.raises(PackageError, match="shared-space migration"):
        with storage(SimpleNamespace(storage_backend=backend, shared_spaces_enabled=True)):
            pytest.fail("shared instance must not be opened")


def test_legacy_vector_name_uses_factory_normalization():
    from service.migration.description import compatibility

    source = source_environment()
    source['vector_storage']['backend'] = ' Milvus '
    cfg = target_config()
    cfg.vector_db_type = ' ChRoMa '
    validate_migration_scope({'source_environment': source}, cfg)
    target = deepcopy(source)
    target['vector_storage']['backend'] = 'milvus'
    assert 'vector_storage.backend' not in compatibility(source, target)['changes']
    assert source['vector_storage']['backend'] == ' Milvus '
