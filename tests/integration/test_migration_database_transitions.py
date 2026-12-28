"""Online SQL migration between two disposable database clusters."""
import pytest

from tests.integration import test_memory_migration as common

pytestmark = pytest.mark.integration


@pytest.mark.parametrize('source_type,target_type,target_vector', [
    ('postgresql', 'opengauss', 'chroma'), ('opengauss', 'postgresql', 'chroma'),
    ('postgresql', 'opengauss', 'opengauss'),
])
def test_cross_sql_database_type(tmp_path, source_type, target_type, target_vector):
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
        target.vector_db_type = target_vector
        target.opengauss_connection_string = target.sql_connection_string
        target.vector_db_dialect = target_type
        with storage(source) as adapter:
            for kind, rows in common.fixtures().items():
                adapter.restore(kind, rows)
            if source.vector_db_type != target_vector:
                common.populate_source_index(source, adapter, tmp_path / 'source-index.sqlite')
        existing = dict(common.fixtures()['archives'][0], archive_id='target-only')
        with storage(target) as adapter:
            adapter.restore('archives', [existing])
            original_archives = list(adapter.records('archives'))
        from tests.migration_support import write_described_package
        from tests.unit.service.migration.test_engine import node
        old_node = dict(node(), uri='ctx://acme/users/alice/memories/preferences/old-target')
        seed = tmp_path / 'seed.tar.gz'
        write_described_package(seed, {'nodes': [old_node], 'archives': [], 'relations': []},
                                source_backend='sql', source_version='test', database_type=target_type, vector_backend=target_vector)
        MigrationHarness(target).import_package(seed)
        with storage(target) as adapter:
            original_nodes = list(adapter.records('nodes'))
        path = tmp_path / 'database.tar.gz'
        expected = MigrationHarness(source).export(path)['data']
        migration = MigrationHarness(target)
        preview = migration.preview(path)
        assert 'content_storage.database_type' in preview['compatibility']['changes']
        assert ('vector_storage.backend' in preview['compatibility']['changes']) == (source.vector_db_type != target_vector)
        result = _kill_recover_and_retry(target, path, tmp_path, original_archives, original_nodes)
        assert result['data']['nodes']['count'] == expected['nodes']['count'] + len(original_nodes)
        assert result['data']['relations'] == expected['relations']
        assert result['index_records'] > 0
        with storage(source) as src, storage(target) as dst:
            archives = sorted(original_archives + list(src.records('archives')), key=lambda r: r['archive_id'])
            assert sorted(dst.records('archives'), key=lambda r: r['archive_id']) == archives
            nodes = {row['uri']: row for row in dst.records('nodes')}
            for row in src.records('nodes'):
                assert nodes[row['uri']]['content'] == row['content']


def _kill_recover_and_retry(cfg, package, tmp_path, original_archives, original_nodes):
    import multiprocessing
    import time
    from uuid import uuid4

    from flask import Flask
    from server.migration_api import create_migration_blueprint
    from service.migration.storage import storage
    from server.service_factory import close_service, create_service
    from service.migration.instance import InstanceMigration
    from service.migration.jobs import InstanceJobs
    from tests.migration_support import iter_vector_records_for_recovery

    cfg.role_control_enabled, cfg.root_api_key = True, uuid4().hex
    cfg.migration_workspace = str(tmp_path / 'control')
    assets = tmp_path / 'assets'
    assets.mkdir()
    cfg.migration_asset_root = str(assets)
    observer = create_service(cfg)
    context = multiprocessing.get_context('spawn')
    receiver, sender = context.Pipe(duplex=False)
    processes = []
    try:
        migration = InstanceMigration(observer, asset_root=assets)
        jobs = InstanceJobs(migration)
        with package.open('rb') as stream:
            artifact = jobs.upload(stream)['artifact_id']
        preview, task, recovery = [str(uuid4()) for _ in range(3)]
        jobs.submit('preflight', identity=preview, artifact=artifact)
        deadline = time.monotonic() + 60
        while jobs.get(preview)['status'] == 'running' and time.monotonic() < deadline:
            time.sleep(.05)
        assert jobs.get(preview)['status'] == 'succeeded', jobs.get(preview)

        def start(*args):
            process = context.Process(target=common._run_crash_recovery_job, args=(cfg, *args))
            process.start()
            processes.append(process)
            return process

        def vectors():
            index = observer._get_shared_vector_index()
            return {record.id: record for record in iter_vector_records_for_recovery(index)}
        original_vectors = vectors()
        assert original_vectors
        worker = start('import', task, artifact, None, preview, sender)
        assert receiver.poll(60), jobs.get(task)
        assert len(set(receiver.recv()) - original_vectors.keys()) == 1
        worker.kill()
        worker.join(10)
        assert worker.exitcode is not None and worker.exitcode != 0
        jobs.recent()
        assert jobs.get(task)['phase'] == 'interrupted'
        assert migration.gate.status(task) is not None
        successor = start('recover', recovery, None, task, None, None)
        successor.join(60)
        assert successor.exitcode == 0
        assert jobs.get(recovery)['result']['outcome'] == 'restored'
        assert migration.gate.status() is None
        assert vectors() == original_vectors
        with storage(cfg) as adapter:
            assert list(adapter.records('archives')) == original_archives
            assert list(adapter.records('nodes')) == original_nodes
            assert list(adapter.records('relations')) == []

        app = Flask(__name__)
        app.register_blueprint(create_migration_blueprint(lambda: observer))
        client = app.test_client()
        headers = {'X-API-Key': cfg.root_api_key}
        retry = str(uuid4())
        response = client.post('/api/v1/migration/jobs', headers=headers, json={
            'kind': 'import', 'request_id': retry, 'artifact_id': artifact,
            'preflight_id': preview, 'maintenance_confirmed': True})
        assert response.status_code == 202 and response.json['job_id'] == retry, response.json
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            response = client.get('/api/v1/migration/jobs/' + retry, headers=headers)
            assert response.status_code == 200, response.json
            state = response.json
            if state['status'] != 'running':
                assert state['status'] == 'succeeded', state
                assert state['result']['outcome'] == 'succeeded'
                return state['result']
            time.sleep(.05)
        pytest.fail('retry did not finish in the original migration workspace')
    finally:
        for process in processes:
            if process.is_alive():
                process.kill()
            process.join(5)
        receiver.close()
        sender.close()
        close_service(observer)
