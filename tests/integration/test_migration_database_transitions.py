"""Online SQL migration between two disposable database clusters."""
import pytest

from tests.integration import test_memory_migration as common


@pytest.mark.parametrize('source_type,target_type', [
    ('postgresql', 'opengauss'), ('opengauss', 'postgresql'),
])
def test_cross_sql_database_type(tmp_path, source_type, target_type):
    import os
    from uuid import uuid4
    from contextlib import ExitStack
    import psycopg2
    from psycopg2.extensions import make_dsn
    from providers.unified_config import OgMemConfig
    from service.migration.storage import storage
    from tests.migration_support import MigrationHarness

    pytest.importorskip('chromadb')
    admins = {name: os.environ.get('MIGRATION_TEST_' + name.upper() + '_ADMIN_DSN')
              for name in ('postgresql', 'opengauss')}
    if not all(admins.values()):
        pytest.skip('isolated PostgreSQL and openGauss administrator DSNs required')
    def drop(admin, database):
        conn = psycopg2.connect(admin)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute('DROP DATABASE ' + database)
        finally:
            conn.close()
    with ExitStack() as cleanup:
        configs = []
        for label, dialect in [('source', source_type), ('target', target_type)]:
            database = 'migration_' + uuid4().hex
            conn = psycopg2.connect(admins[dialect])
            conn.autocommit = True
            try:
                with conn.cursor() as cur:
                    cur.execute('CREATE DATABASE ' + database + (
                        " DBCOMPATIBILITY 'PG'" if dialect == 'opengauss' else ''))
                cleanup.callback(drop, admins[dialect], database)
            finally:
                conn.close()
            configs.append(OgMemConfig(storage_backend='sql', sql_dialect=dialect,
                sql_connection_string=make_dsn(admins[dialect], dbname=database),
                provider='mock', embedding_provider='mock', vector_db_type='chroma',
                opengauss_dimension=8, graph_backend='none', retrieval_hybrid_enabled=False,
                chroma_persist_directory=str(tmp_path / label)))
        source, target = configs
        with storage(source) as adapter:
            for kind, rows in common.fixtures().items():
                adapter.restore(kind, rows)
        existing = dict(common.fixtures()['archives'][0], archive_id='target-only')
        with storage(target) as adapter:
            adapter.restore('archives', [existing])
            original_archives = list(adapter.records('archives'))
        path = tmp_path / 'database.tar.gz'
        expected = MigrationHarness(source).export(path)['data']
        migration = MigrationHarness(target)
        preview = migration.preview(path)
        assert 'content_storage.database_type' in preview['compatibility']['changes']
        def interrupt_indexing(**state):
            if state.get('phase') == 'reindexing' and state.get('index_records', 0) > 0:
                raise RuntimeError('index batch interrupted')

        with pytest.raises(RuntimeError, match='index batch interrupted'):
            migration.import_package(path, progress=interrupt_indexing)
        with storage(target) as adapter:
            assert list(adapter.records('archives')) == original_archives
            assert list(adapter.records('nodes')) == []
            assert list(adapter.records('relations')) == []

        result = migration.import_package(path)
        assert result['data']['nodes']['count'] == expected['nodes']['count']
        assert result['data']['relations'] == expected['relations']
        assert result['index_records'] > 0
        with storage(source) as src, storage(target) as dst:
            archives = sorted(original_archives + list(src.records('archives')), key=lambda r: r['archive_id'])
            assert sorted(dst.records('archives'), key=lambda r: r['archive_id']) == archives
            nodes = {row['uri']: row for row in dst.records('nodes')}
            for row in src.records('nodes'):
                assert nodes[row['uri']]['content'] == row['content']
