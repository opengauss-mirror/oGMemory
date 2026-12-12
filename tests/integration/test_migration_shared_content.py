"""Real shared-catalog producer/adapter/reader contract on isolated databases."""
import os
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from uuid import uuid4

import pytest


pytestmark = pytest.mark.integration


def _vector_count(service):
    vector = service._get_shared_vector_index()
    return getattr(vector, 'migration_record_count', vector.count)()


@contextmanager
def shared_deployment(tmp_path, backend, authority, monkeypatch, *, second_space=False):
    dsn = os.environ.get('MIGRATION_TEST_ADMIN_DSN')
    if not dsn:
        pytest.skip('MIGRATION_TEST_ADMIN_DSN selects a dedicated admin database')
    if backend == 'agfs' and not os.environ.get('AGFS_NATIVE_LIBRARY'):
        pytest.skip('AGFS_NATIVE_LIBRARY selects a real native AGFS runtime')
    import psycopg2
    import yaml
    from psycopg2 import sql
    from psycopg2.extensions import make_dsn

    from core.models import RequestContext, Role
    from providers.unified_config import OgMemConfig
    from server.service_factory import close_service, create_service
    from service.shared_memory import SharedMemoryRetrievalService
    from service.space_lifecycle import SpaceMemoryWorker
    from tests.integration.test_shared_space_lifecycle import EvidenceLLM, project_items
    from tests.unit.commit.test_memory_identity import memory

    # This suite executes the real worker explicitly with EvidenceLLM.
    # Do not let an automatic worker claim the same job with another model.
    monkeypatch.setattr(SpaceMemoryWorker, 'start', lambda self: None)
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    names, services, configs = [], [], []
    native = tmp_path / 'native.yaml'
    native_data = tmp_path / 'content'
    native_data.mkdir()
    mount = '/migration-' + uuid4().hex
    native.write_text(yaml.safe_dump({'plugins': {'localfs': {
        'enabled': True, 'path': mount, 'config': {'local_dir': str(native_data)},
    }}}))
    try:
        with admin.cursor() as cur:
            cur.execute('SELECT version()')
            dialect = 'opengauss' if 'opengauss' in cur.fetchone()[0].lower() else 'postgresql'
            for side in ('source', 'target'):
                name = 'migration_' + side + '_' + uuid4().hex[:10]
                cur.execute(sql.SQL('CREATE DATABASE {}' + (" DBCOMPATIBILITY 'PG'" if dialect == 'opengauss' else '')).format(sql.Identifier(name)))
                names.append(name)
                connection = make_dsn(dsn, dbname=name)
                cfg = OgMemConfig(storage_backend=backend, shared_spaces_enabled=True,
                    sql_connection_string=connection, sql_dialect=dialect,
                    provider='mock', embedding_provider='mock', vector_db_type=os.environ.get('MIGRATION_TEST_VECTOR_BACKEND', 'opengauss'),
                    chroma_persist_directory=str(tmp_path / ('chroma-' + side)),
                    chroma_collection_name='shared_migration',
                    milvus_uri=os.environ.get('OGMEM_TEST_MILVUS_URI', 'http://127.0.0.1:19530'),
                    milvus_collection_name='shared_' + name,
                    vector_db_dialect=dialect, opengauss_connection_string=connection,
                    opengauss_dimension=3, directory_summary_enabled=False,
                    skill_sedimentation_enabled=False, root_api_key='isolated-root',
                    role_control_enabled=True, account_id='acme', user_id='alice',
                    migration_workspace=str(tmp_path / side), agfs_transport='native',
                    agfs_native_library=os.environ.get('AGFS_NATIVE_LIBRARY', ''),
                    agfs_native_config=str(native), agfs_mount_prefix=mount + '/' + side)
                configs.append(cfg)
                service = create_service(cfg)
                services.append(service)
                service.get_key_manager().create_account('acme', 'alice')
                service.get_key_manager().register_user('acme', 'bob',
                    role='admin' if authority == 'admin_changed' and side == 'source' else 'user')
                service.get_key_manager().register_user('acme', 'outsider')
        ctx = RequestContext('acme', 'alice', '', 'migration', 'test', Role.MEMBER)
        result = services[0].get_write_api().write_memory(
            replace(memory('editor', category='preference', content='Prefer compact explanations.'), provenance_ids=[]), ctx)
        uri = result['target_uri']
        repo = services[0].get_space_repository()
        repo.create_space(ctx, {'space_id': 'team', 'name': 'Team'})
        repo.set_members(ctx, 'team', {'members': [
            {'principal': 'user:alice', 'role': 'manager'},
            {'principal': 'user:bob', 'role': 'member'},
        ]}, expected_rev=1)
        if second_space:
            repo.create_space(ctx, {'space_id': 'independent', 'name': 'Independent'})
        grantor = replace(ctx, user_id='bob', role=Role.ADMIN) if authority == 'admin_changed' else ctx
        repo.put_source(grantor, 'team', 'alice-source', {'principal': 'user:alice', 'memory_types': ['preference']}, expected_rev=0)
        if authority == 'agent_owner_changed':
            for service, owner in zip(services, ('bob', 'alice'), strict=True):
                with service.get_space_repository().transaction('acme') as cur:
                    cur.execute("INSERT INTO cp_agents(account_id,agent_id,owner_user_id) VALUES('acme','worker',%s)", (owner,))
            repo.set_members(ctx, 'team', {'members': [
                {'principal': 'user:alice', 'role': 'manager'}, {'principal': 'user:bob', 'role': 'member'},
                {'principal': 'agent:worker', 'role': 'member'},
            ]}, expected_rev=repo.permissions(ctx, 'team')['authz_rev'])
            repo.put_source(replace(ctx, user_id='bob'), 'team', 'agent-source',
                            {'principal': 'agent:worker', 'memory_types': ['case']}, expected_rev=0)
        repo.save_rule(ctx, 'team', 'preferences', {'name': 'Shared preferences', 'spec': {
            'memory_types': ['preference'], 'description': 'Reusable preferences',
            'trigger_policy': {'debounce_seconds': 0, 'min_interval_seconds': 0, 'reconcile_seconds': 1},
        }}, expected_rev=0)
        worker = SpaceMemoryWorker(repo, EvidenceLLM(), worker_count=1)
        repo.dispatch_source_events(ctx.account_id)
        with repo.transaction(ctx.account_id) as cur:
            cur.execute('UPDATE space_rule_runtime SET next_run_at=NOW() WHERE account_id=%s', (ctx.account_id,))
        repo.reconcile_due_rules(ctx.account_id)
        job = repo.claim_job(ctx.account_id)
        assert job is not None
        worker._execute(job)
        completed = next(row for row in repo.list_jobs(ctx, 'team')['items'] if row['job_id'] == job['job_id'])
        assert completed['state'] == 'SUCCEEDED', completed.get('last_error')
        assert len(completed['result']['items']) == 1
        project_items(repo, ctx)
        assert SharedMemoryRetrievalService(repo).search(replace(ctx, user_id='bob'), 'compact', ['team'])['total'] == 1
        yield services, configs, ctx, uri, completed
    finally:
        for service in services:
            close_service(service)
        with admin.cursor() as cur:
            for name in reversed(names):
                cur.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(name)))
        admin.close()


@contextmanager
def shared_migration_target(tmp_path, backend, monkeypatch):
    from service.migration.instance import InstanceMigration

    with shared_deployment(tmp_path, backend, 'same', monkeypatch) as (services, configs, *_):
        archive = tmp_path / 'shared.tar.gz'
        InstanceMigration(services[0]).export(archive, task=str(uuid4()))
        target = InstanceMigration(services[1])
        selection = target.preview(archive)['shared_spaces']
        assert selection['action'] == 'import'
        yield target, archive, selection, configs[1].sql_connection_string


@pytest.mark.parametrize('backend', ['sql', 'agfs'])
def test_sql_recovery_rejects_schema_drift_in_preview_and_import(tmp_path, backend, monkeypatch):
    import psycopg2

    from service.migration.package import PackageError

    with shared_migration_target(tmp_path, backend, monkeypatch) as (migration, package_path, choice, dsn):
        with closing(psycopg2.connect(dsn)) as conn, conn, conn.cursor() as cur:
            cur.execute("CREATE FUNCTION unexpected_migration_trigger() RETURNS trigger "
                        "AS $$ BEGIN RETURN NEW; END; $$ LANGUAGE plpgsql")
            cur.execute("CREATE TRIGGER unexpected_migration_trigger BEFORE INSERT ON context_nodes "
                        "FOR EACH ROW EXECUTE PROCEDURE unexpected_migration_trigger()")
        # There was a successful preview before the schema change.
        with pytest.raises(PackageError, match=r'context_nodes\.unexpected_migration_trigger'):
            migration.preview(package_path)
        with pytest.raises(PackageError, match=r'context_nodes\.unexpected_migration_trigger'):
            migration.merge(package_path, task=str(uuid4()), shared_selection=choice)
        assert migration.gate.status() is None
        assert _vector_count(migration.service) == 0


def test_sql_vector_recovery_rejects_schema_drift_in_preview_and_import(tmp_path, monkeypatch):
    import psycopg2
    from psycopg2 import sql

    from service.migration.package import PackageError

    monkeypatch.setenv('MIGRATION_TEST_VECTOR_BACKEND', 'opengauss')
    with shared_migration_target(tmp_path, 'agfs', monkeypatch) as (migration, archive, selection, dsn):
        with closing(psycopg2.connect(dsn)) as conn, conn, conn.cursor() as cur:
            cur.execute("CREATE FUNCTION unexpected_vector_trigger() RETURNS trigger "
                        "AS $$ BEGIN RETURN NEW; END; $$ LANGUAGE plpgsql")
            cur.execute(sql.SQL("CREATE TRIGGER unexpected_vector_trigger BEFORE INSERT ON {} "
                                "FOR EACH ROW EXECUTE PROCEDURE unexpected_vector_trigger()")
                        .format(sql.Identifier(migration.cfg.opengauss_table_name)))
        with pytest.raises(PackageError, match=r'vectors: .*unexpected_vector_trigger'):
            migration.preview(archive)
        with pytest.raises(PackageError, match='unexpected_vector_trigger'):
            migration.merge(archive, task=str(uuid4()), shared_selection=selection)
        assert migration.gate.status() is None
        assert _vector_count(migration.service) == 0


@pytest.mark.parametrize('backend', ['sql', 'agfs'])
def test_failed_import_restores_sql_account_directories(tmp_path, backend, monkeypatch):
    import psycopg2
    from psycopg2 import sql

    from service.migration.rebuild import Rebuilder

    with shared_migration_target(tmp_path, backend, monkeypatch) as (migration, package_path, choice, dsn):
        directories = ('billing_storage_accounts', 'outbox_known_accounts', 'code_workspace_sync_accounts')

        def read_directories():
            with closing(psycopg2.connect(dsn)) as conn, conn.cursor() as cur:
                rows = {}
                for name in directories:
                    cur.execute(sql.SQL("SELECT account_id FROM {} ORDER BY account_id").format(sql.Identifier(name)))
                    rows[name] = [row[0] for row in cur.fetchall()]
                return rows

        with closing(psycopg2.connect(dsn)) as conn, conn, conn.cursor() as cur:
            for name in directories:
                cur.execute(sql.SQL("INSERT INTO {} (account_id) VALUES ('original')").format(sql.Identifier(name)))
        original_directories = read_directories()

        def reject_verification(self, inv):
            # Exercise all three real triggers during the failed mutation.
            with closing(psycopg2.connect(dsn)) as conn, conn, conn.cursor() as cur:
                cur.execute("SELECT set_config('app.account_id','during-import',true), "
                            "set_config('app.scope_mode','system_worker',true), "
                            "set_config('app.owner_spaces','{}',true)")
                cur.execute("INSERT INTO context_nodes (uri,account_id,owner_space,category,context_type) VALUES "
                            "('ctx://during-import/users/alice/memories/preferences/test',"
                            "'during-import','user:alice','preference','MEMORY')")
                cur.execute("INSERT INTO outbox_events (event_id,event_type,uri,account_id,status) "
                            "VALUES ('rollback-registry-test','UPSERT_CONTEXT','test','during-import','DONE')")
                cur.execute("INSERT INTO code_workspace_sync_roots (account_id,root_id) "
                            "VALUES ('during-import','rollback-registry-test')")
            assert all('during-import' in rows for rows in read_directories().values())
            raise RuntimeError('injected failure after SQL account registration')

        task = str(uuid4())
        monkeypatch.setattr(Rebuilder, 'verify', reject_verification)
        with pytest.raises(RuntimeError, match='injected failure'):
            migration.merge(package_path, task=task, shared_selection=choice)
        assert migration.gate.outcome(task)['phase'] == 'restored'
        assert migration.gate.status() is None
        assert read_directories() == original_directories


@pytest.mark.parametrize('backend', ['sql', 'agfs'])
@pytest.mark.parametrize('authority', ['same', 'admin_changed', 'agent_owner_changed'])
@pytest.mark.parametrize('workflow', ['adapter', 'online', 'dependency'])
def test_shared_catalog_preserves_produced_content_and_evidence(tmp_path, backend, authority, workflow, monkeypatch):
    from server.service_factory import close_service, create_service
    from service.shared_memory import SharedMemoryRetrievalService
    from tests.unit.commit.test_memory_identity import memory
    from service.migration.engine import MigrationService, inventory
    from service.migration.instance import InstanceMigration
    from service.migration.package import PackageError, open_package
    from service.migration.rebuild import Rebuilder
    from service.migration.shared_storage import SharedStorage
    from service.migration.space_catalog import COLUMNS, SpaceCatalog, record_key
    from service.migration.space_inventory import SpaceInventory
    from service.migration.space_selection import select_spaces

    second_space = workflow == 'online' and authority != 'same'
    with shared_deployment(tmp_path, backend, authority, monkeypatch, second_space=second_space) as deployment:
        services, configs, ctx, uri, completed = deployment
        repo = services[0].get_space_repository()
        if workflow == 'adapter':
            rule = repo.list_rules(ctx, 'team', 'preferences')['items'][0]
            repo.save_rule(ctx, 'team', 'preferences', {'name': 'Updated preferences', 'spec': rule['spec']},
                           expected_rev=1)
        if workflow == 'online' and authority == 'same':
            if backend == 'sql':
                # A pre-epoch installation can still have visible historical evidence.
                with repo.transaction('acme') as cur:
                    cur.execute('ALTER TABLE context_nodes DISABLE TRIGGER ogmemory_space_source_revision')
                    cur.execute("UPDATE context_nodes SET metadata=metadata-'shared_source_epoch' WHERE uri=%s", (uri,))
                    cur.execute("UPDATE space_item_sources SET source_epoch='' WHERE source_uri=%s", (uri,))
                    cur.execute('ALTER TABLE context_nodes ENABLE TRIGGER ogmemory_space_source_revision')
            for service in services:
                service.get_key_manager().register_user('acme', 'carol')
            repo.set_members(ctx, 'team', {'members': [
                {'principal': 'user:alice', 'role': 'manager'},
                {'principal': 'user:bob', 'role': 'member'},
                {'principal': 'user:carol', 'role': 'member'},
            ]}, expected_rev=repo.permissions(ctx, 'team')['authz_rev'])
            repo.set_acl(ctx, 'team', {'item_id': completed['result']['items'][0]['item_id'],
                                      'mode': 'restricted', 'readers': ['user:bob']},
                         expected_rev=repo.permissions(ctx, 'team')['authz_rev'])
            assert not SharedMemoryRetrievalService(repo).search(
                replace(ctx, user_id='carol'), 'compact', ['team'])['total']
            from service.migration.snapshot import SourceSnapshot

            def last_used():
                with repo.transaction('acme', write=False) as cur:
                    cur.execute("SELECT last_used_at FROM space_items WHERE account_id='acme' AND space_id='team'")
                    return [row['last_used_at'] for row in cur.fetchall()]
            with repo.transaction('acme') as cur:
                cur.execute("UPDATE space_items SET last_used_at=NULL WHERE account_id='acme' AND space_id='team'")
            with SourceSnapshot(services[0]._admission.store, 'read-touch-' + uuid4().hex).scope():
                assert SharedMemoryRetrievalService(repo).search(replace(ctx, user_id='bob'), 'compact', ['team'])['total'] == 1
                assert last_used() and all(value is None for value in last_used())
            assert SharedMemoryRetrievalService(repo).search(replace(ctx, user_id='bob'), 'compact', ['team'])['total'] == 1
            assert all(value is not None for value in last_used())
        dependent_uri = None
        if workflow == 'dependency':
            from core.provenance_resolver import ProvenanceResolver
            shared_uri = completed['result']['items'][0]['uri']
            dependent = replace(memory('shared-reference', category='preference', content='Follow the shared explanation style.'),
                provenance_ids=[ProvenanceResolver.build_id('memory', shared_uri, 'L2')])
            dependent_uri = services[0].get_write_api().write_memory(dependent, ctx)['target_uri']
        package_path = tmp_path / 'shared.tar.gz'
        if workflow != 'adapter':
            report = InstanceMigration(services[0]).export(package_path, task='snapshot-' + uuid4().hex)
        for service in services:
            close_service(service)
        services.clear()
        if workflow == 'adapter':
            report = MigrationService(configs[0]).export(package_path)
        assert report['shared_spaces'] == {'spaces': 2 if second_space else 1, 'action': 'exported'}
        with open_package(package_path) as package:
            assert package.manifest['format_version'] == 2
            packaged_nodes = list(package.records('space_nodes'))
            packaged_catalog = list(package.records('spaces'))
        if workflow != 'adapter':
            service = create_service(configs[1])
            services.append(service)
            migration = InstanceMigration(service)
            if dependent_uri and authority != 'same':
                with pytest.raises(PackageError, match='depend on skipped'):
                    migration.preview(package_path)
                assert _vector_count(service) == 0
                return
            preview = migration.preview(package_path)
            choice = preview['shared_spaces']
            assert choice['action'] == ('import' if authority == 'same' else 'skipped')
            if authority == 'same' and workflow == 'online':
                # Change real target identity state after preview, in both
                # directions; neither stale selection may write business data.
                for status in ('deleted', 'active'):
                    confirmed = migration.preview(package_path)['shared_spaces']
                    with service.get_space_repository().transaction('acme') as cur:
                        cur.execute("UPDATE cp_users SET status=%s WHERE account_id='acme' AND user_id='bob'", (status,))
                    with pytest.raises(PackageError, match='selection changed'):
                        migration.merge(package_path, task='changed-' + uuid4().hex, shared_selection=confirmed)
                    with closing(SharedStorage(configs[1])) as unchanged:
                        assert list(unchanged.records('nodes')) == []
                        assert list(SpaceCatalog(unchanged).records()) == []
                    assert _vector_count(service) == 0
            if authority == 'same':
                def reject_verification(self, inv):
                    if workflow == 'dependency':
                        raise SystemExit('injected executor interruption')
                    raise RuntimeError('injected failure after shared restore and index writes')
                failed_task = 'shared-failed-' + uuid4().hex
                with monkeypatch.context() as patch:
                    patch.setattr(Rebuilder, 'verify', reject_verification)
                    with pytest.raises(SystemExit if workflow == 'dependency' else RuntimeError, match='injected'):
                        migration.merge(package_path, task=failed_task, shared_selection=choice)
                if workflow == 'dependency':
                    assert migration.gate.outcome(failed_task)['phase'] == 'modifying'
                    assert migration.recover(task=failed_task)['phase'] == 'restored'
                assert migration.gate.outcome(failed_task)['phase'] == 'restored'
                with closing(SharedStorage(configs[1])) as restored:
                    assert list(restored.records('nodes')) == []
                    assert list(restored.records('space_nodes')) == []
                    assert list(SpaceCatalog(restored).records()) == []
                assert _vector_count(service) == 0
                assert migration.gate.status() is None
                search = service.get_shared_memory_retrieval('keyword')
                for user in ('bob', 'outsider'):
                    assert not search.search(replace(ctx, user_id=user), 'compact', ['team'])['total']
            task = str(uuid4())
            if workflow == 'online':
                from flask import Flask
                from server.migration_api import create_migration_blueprint

                app = Flask(__name__)
                app.register_blueprint(create_migration_blueprint(lambda: service))
                client = app.test_client()
                headers = {'X-API-Key': configs[1].root_api_key}
                uploaded = client.post('/api/v1/migration/uploads', data=package_path.read_bytes(),
                                       content_type='application/octet-stream', headers=headers)
                assert uploaded.status_code == 201
                artifact = uploaded.json['artifact_id']
                def submit(kind, request_id, **kwargs):
                    response = client.post('/api/v1/migration/jobs', headers=headers, json={
                        'kind': kind, 'request_id': request_id, 'artifact_id': artifact, **kwargs})
                    assert response.status_code == 202, response.json
                    deadline = time.monotonic() + 60
                    while time.monotonic() < deadline:
                        job = client.get('/api/v1/migration/jobs/' + request_id, headers=headers).json
                        if job['status'] != 'running':
                            assert job['status'] == 'succeeded', job
                            return job
                        time.sleep(.05)
                    pytest.fail('shared migration job timed out')
                preflight = submit('preflight', str(uuid4()), archive_name=package_path.name)
                assert preflight['result']['shared_spaces'] == choice
                imported = submit('import', task, preflight_id=preflight['id'], maintenance_confirmed=True)
                assert imported['result']['shared_spaces'] == choice
                assert imported['archive_name'] == preflight['archive_name'] == package_path.name
                # A receipt stays replayable, but this same preflight cannot start another import.
                confirmation = dict(preflight_id=preflight['id'], maintenance_confirmed=True)
                assert submit('import', task, **confirmation)['shared_selection'] == choice
                stale = client.post('/api/v1/migration/jobs', headers=headers, json={
                    'kind': 'import', 'request_id': str(uuid4()), 'artifact_id': artifact, **confirmation})
                assert stale.status_code == 409 and '预检已过期' in stale.json['error']
            else:
                assert migration.merge(package_path, task=task, shared_selection=choice)['phase'] == 'succeeded'
            assert migration.merge(package_path, task=task, shared_selection=choice)['phase'] == 'succeeded'
            assert service.get_read_api().read_memory(uri, ctx).content_excerpt == 'Prefer compact explanations.'
            if dependent_uri:
                assert service.get_read_api().read_memory(dependent_uri, ctx).content_excerpt == 'Follow the shared explanation style.'
            for mode in ('keyword', 'semantic', 'hybrid'):
                search = service.get_shared_memory_retrieval(mode)
                found = search.search(replace(ctx, user_id='bob'), 'compact', ['team'], mode=mode)
                assert found['total'] == int(authority == 'same')
                if workflow == 'online' and authority == 'same':
                    assert not search.search(replace(ctx, user_id='carol'), 'compact', ['team'], mode=mode)['total']
                assert search.search(replace(ctx, user_id='outsider'), 'compact', ['team'], mode=mode)['total'] == 0
            if authority != 'same':
                with closing(SharedStorage(configs[1])) as skipped:
                    assert not list(SpaceCatalog(skipped).records())
                    assert not list(skipped.records('space_nodes'))
            if authority == 'same':
                assert service.get_space_repository().list_rules(ctx, 'team')['items'][0]['state'] == 'PAUSED'
                # A second task sees a nonempty target and skips the whole space.
                if dependent_uri:
                    with pytest.raises(PackageError, match='depend on skipped'):
                        migration.preview(package_path)
                    return
                if workflow == 'online':
                    from tests.migration_support import write_described_package
                    from tests.unit.service.migration.test_engine import node
                    ordinary = dict(node(), uri=uri.rsplit('/', 1)[0] + '/fresh-source')
                    v1 = tmp_path / 'ordinary.tar.gz'
                    write_described_package(v1, {'nodes': [ordinary], 'archives': [], 'relations': []},
                                            source_backend=backend, source_version='test',
                                            vector_backend=configs[1].vector_db_type, database_type=configs[1].sql_dialect)
                    with pytest.raises(PackageError, match='online import'):
                        MigrationService(configs[1]).preflight(v1)
                    assert migration.merge(v1, task=str(uuid4()))['phase'] == 'succeeded'
                    with closing(SharedStorage(configs[1])) as adapter:
                        fresh = next(row for row in adapter.records('nodes') if row['uri'] == ordinary['uri'])
                        assert len(fresh['metadata']['shared_source_epoch']) == 32
                preview = migration.preview(package_path)
                assert preview['shared_spaces']['reason'] == 'target_business_not_empty'
                repeated = migration.merge(package_path, task='shared-repeat-' + uuid4().hex,
                                           shared_selection=preview['shared_spaces'])
                assert repeated['phase'] == 'succeeded'
            return
        source, target = (SharedStorage(cfg) for cfg in configs)
        try:
            records = list(source.records('nodes'))
            record = next(row for row in records if row['uri'] == uri)
            assert record['metadata']['shared_source_epoch']
            assert 'agfs_content' not in record['metadata']
            source_catalog, target_catalog = SpaceCatalog(source), SpaceCatalog(target)
            assert source_catalog.description() == target_catalog.description()
            catalog = list(source_catalog.records())
            shared_nodes = list(source.records('space_nodes'))
            assert packaged_nodes == shared_nodes
            def order(entry):
                return entry['table'], record_key(entry['table'], entry['row'])
            assert sorted(packaged_catalog, key=order) == sorted(catalog, key=order)
            assert len(shared_nodes) == 1
            with inventory(tmp_path / 'ordinary.sqlite', source.records) as ordinary:
                spaces = SpaceInventory(tmp_path / 'spaces.sqlite', catalog, shared_nodes)
                try:
                    spaces.validate_dependencies(ordinary)
                    with inventory(tmp_path / 'empty-target.sqlite', target.records) as empty_target:
                        class EmptyVector:
                            def count(self):
                                return 0
                        selection = select_spaces({'source_backend': backend,
                            'shared_spaces': source_catalog.description()}, spaces, configs[1],
                            target, empty_target, EmptyVector())
                    if authority != 'same':
                        assert selection['action'] == 'skipped'
                        assert selection['reason'] == 'target_source_authority_changed'
                        assert list(target.records('nodes')) == []
                        assert list(target.records('space_nodes')) == []
                        assert list(target_catalog.records()) == []
                        return
                    assert selection['action'] == 'import'
                finally:
                    spaces.close()
            target.restore('nodes', records)
            assert list(target.records('nodes')) == records
            target.restore('space_nodes', shared_nodes)
            def reader(table):
                return (record['row'] for record in catalog if record['table'] == table)
            with closing(SpaceInventory(tmp_path / 'restore.sqlite', catalog)) as restore_inventory:
                target_catalog.restore(restore_inventory)
            actual = list(target_catalog.records())
            for table in COLUMNS:
                expected = list(reader(table))
                restored = [record['row'] for record in actual if record['table'] == table]
                if table == 'space_rules':
                    assert [(row['rule_rev'], row['state']) for row in restored] == [(2, 'PAUSED')]
                elif table == 'space_rule_revisions':
                    assert sorted((row['rule_rev'], row['state']) for row in restored) == [(1, 'ACTIVE'), (2, 'PAUSED')]
                if table in {'space_rules', 'space_rule_revisions'}:
                    assert [{k: v for k, v in row.items() if k != 'state'} for row in restored] == [
                        {k: v for k, v in row.items() if k != 'state'} for row in expected
                    ]
                else:
                    assert restored == expected
            # This is the normal service content reader, not a SQL text query.
            service = create_service(configs[1])
            services.append(service)
            read = service.get_read_api().read_memory(uri, ctx)
            assert read.content_excerpt == 'Prefer compact explanations.'
            target_repo = service.get_space_repository()
            bob = replace(ctx, user_id='bob')
            assert target_repo.permissions(bob, 'team')['capabilities']['search']
            assert target_repo.list_rules(ctx, 'team')['items'][0]['state'] == 'PAUSED'
            search = SharedMemoryRetrievalService(target_repo)
            assert search.search(bob, 'compact', ['team'])['total'] == 0
            index = Rebuilder(configs[1])
            try:
                index.probe()
                with pytest.raises(PackageError, match='index record'):
                    target.publish_space_projections(shared_nodes, index.vector)
                # Reuse the ordinary embedding/upsert path with the shared records.
                with inventory(tmp_path / 'rebuild.sqlite', lambda kind: ()) as empty:
                    index.rebuild(empty, lambda **kw: None, changed=lambda: iter(shared_nodes))
                target.publish_space_projections(shared_nodes, index.vector)
            finally:
                index.close()
            provider = configs[1].to_provider_config()
            vector, embedder = provider.create_vector_index(), provider.create_embedder()
            try:
                search = SharedMemoryRetrievalService(target_repo, vector, embedder)
                for mode in ('keyword', 'semantic', 'hybrid'):
                    result = search.search(bob, 'compact', ['team'], mode=mode)
                    assert result['total'] == 1
                    assert result['items'][0]['content'] == 'Prefer compact explanations.'
                    assert result['items'][0]['source_count'] == 1
                    assert search.search(replace(ctx, user_id='outsider'), 'compact', ['team'], mode=mode)['total'] == 0
                with target_repo.transaction('acme', write=False) as cur:
                    cur.execute('SELECT count(*) AS n FROM space_jobs')
                    assert cur.fetchone()['n'] == 0
            finally:
                close_vector = getattr(vector, 'release_for_migration', None) or getattr(vector, 'close', None)
                if callable(close_vector):
                    close_vector()
                close = getattr(embedder, 'close', None)
                if callable(close):
                    close()
            if backend == 'agfs':
                with target.conn.cursor() as cur:
                    cur.execute('SELECT metadata FROM context_nodes WHERE uri=%s', (uri,))
                    pointer = cur.fetchone()[0]['agfs_content']
                assert pointer['path'].startswith(configs[1].agfs_mount_prefix + '/')
        finally:
            source.close()
            target.close()

@pytest.mark.parametrize('backend', ['sql', 'agfs'])
def test_ordinary_conflict_preserves_target_shared_source_identity(tmp_path, backend, monkeypatch):
    from server.service_factory import close_service, create_service
    from service.shared_memory import SharedMemoryRetrievalService
    from tests.unit.commit.test_memory_identity import memory
    from service.migration.engine import inventory
    from service.migration.instance import InstanceMigration
    from service.migration.rebuild import Rebuilder
    from service.migration.shared_storage import SharedStorage
    from service.space_lifecycle import SpaceMemoryWorker
    from tests.integration.test_shared_space_lifecycle import EvidenceLLM, project_items

    with shared_deployment(tmp_path, backend, 'same', monkeypatch) as deployment:
        services, configs, ctx, uri, _ = deployment
        package_path = tmp_path / 'shared.tar.gz'
        InstanceMigration(services[0]).export(package_path, task='snapshot-' + uuid4().hex)
        for service in services:
            close_service(service)
        services.clear()
        service = create_service(configs[1])
        services.append(service)
        migration = InstanceMigration(service)
        service.get_write_api().write_memory(
            replace(memory('editor', category='preference', content='Prefer detailed explanations.'), provenance_ids=[]), ctx)
        target_repo = service.get_space_repository()
        target_repo.create_space(ctx, {'space_id': 'existing', 'name': 'Existing'})
        target_repo.set_members(ctx, 'existing', {'members': [
            {'principal': 'user:alice', 'role': 'manager'},
            {'principal': 'user:bob', 'role': 'member'},
        ]}, expected_rev=1)
        target_repo.put_source(ctx, 'existing', 'alice-source',
            {'principal': 'user:alice', 'memory_types': ['preference']}, expected_rev=0)
        target_repo.save_rule(ctx, 'existing', 'preferences', {'name': 'Preferences', 'spec': {
            'memory_types': ['preference'], 'description': 'Reusable preferences',
            'trigger_policy': {'debounce_seconds': 0, 'min_interval_seconds': 0, 'reconcile_seconds': 1},
        }}, expected_rev=0)

        def recompute(*, background=False):
            target_repo.dispatch_source_events('acme')
            with target_repo.transaction('acme') as cur:
                cur.execute('UPDATE space_rule_runtime SET next_run_at=NOW() WHERE account_id=%s', ('acme',))
            target_repo.reconcile_due_rules('acme')
            job = target_repo.claim_job('acme')
            assert job is not None
            SpaceMemoryWorker(target_repo, EvidenceLLM(), worker_count=1)._execute(job)
            assert next(row for row in target_repo.list_jobs(ctx, 'existing')['items']
                        if row['job_id'] == job['job_id'])['state'] == 'SUCCEEDED'
            if not background:
                project_items(target_repo, ctx)

        recompute()
        with closing(SharedStorage(configs[1])) as existing:
            before = next(row for row in existing.records('nodes') if row['uri'] == uri)
            with inventory(tmp_path / 'seed-index.sqlite', existing.records,
                           shared_records=existing.records('space_nodes')) as inv:
                with closing(Rebuilder(configs[1])) as index:
                    index.probe()
                    index.rebuild(inv, lambda **kw: None)
        search = SharedMemoryRetrievalService(target_repo)
        assert search.search(replace(ctx, user_id='bob'), 'detailed', ['existing'])['total'] == 1
        choice = migration.preview(package_path)['shared_spaces']
        assert choice['reason'] == 'target_business_not_empty'
        assert migration.merge(package_path, task='ordinary-merge-' + uuid4().hex,
                               shared_selection=choice)['phase'] == 'succeeded'
        target_repo = service.get_space_repository()
        search = SharedMemoryRetrievalService(target_repo)
        with closing(SharedStorage(configs[1])) as existing:
            after = next(row for row in existing.records('nodes') if row['uri'] == uri)
        assert after['metadata']['shared_source_epoch'] == before['metadata']['shared_source_epoch']
        assert after['version'] > before['version']
        assert search.search(replace(ctx, user_id='bob'), 'detailed', ['existing'])['total'] == 0
        recompute(background=True)
        search = service.get_shared_memory_retrieval(mode='semantic')
        # Verify the resumed real worker and the configured vector
        # backend, waiting for normal asynchronous publication.
        deadline = time.monotonic() + 45
        while True:
            result = search.search(replace(ctx, user_id='bob'), 'compact', ['existing'], mode='semantic')
            if result['total'] == 1 or time.monotonic() >= deadline:
                break
            time.sleep(.05)
        assert result['total'] == 1, result


@pytest.mark.parametrize(('backend', 'state'), [('sql', 'ARCHIVED'), ('agfs', 'PURGED')])
def test_deleted_evidence_survives_as_invisible_history(tmp_path, backend, state, monkeypatch):
    from service.migration.instance import InstanceMigration
    from service.migration.package import PackageError, open_package

    with shared_deployment(tmp_path, backend, 'same', monkeypatch) as deployment:
        services, _, ctx, uri, _ = deployment
        source, target = services
        repo = source.get_space_repository()
        source._get_context_fs().delete_node(uri, ctx)
        path = tmp_path / 'historical.tar.gz'
        exporter = InstanceMigration(source)
        # The item is still active. An incomplete active dependency must fail.
        with pytest.raises(PackageError, match='evidence is missing'):
            exporter.export(path, task='active-missing')

        repo.delete_rule(ctx, 'team', 'preferences', expected_rev=1)
        assert repo.maintain_due_items(ctx.account_id) == 1
        if state == 'PURGED':
            # Logical purge has committed while the physical reclaim queue is deferred.
            monkeypatch.setattr(repo.content_store, 'reclaim_deleted_content', lambda *args: None)
            with repo.transaction(ctx.account_id) as cur:
                cur.execute("UPDATE space_items SET purge_after=NOW() WHERE account_id=%s", (ctx.account_id,))
            assert repo.maintain_due_items(ctx.account_id) == 1
        exporter.export(path, task='historical-export')
        with open_package(path) as package:
            catalog = list(package.records('spaces'))
            evidence, = [r['row'] for r in catalog if r['table'] == 'space_item_sources']
            assert evidence['source_uri'] == uri
            assert [r['row']['state'] for r in catalog if r['table'] == 'space_items'] == [state]

        importer = InstanceMigration(target)
        selection = importer.preview(path)['shared_spaces']
        assert selection['action'] == 'import'
        assert importer.merge(path, task='historical-import', shared_selection=selection)['phase'] == 'succeeded'
        with target.get_space_repository().transaction(ctx.account_id, write=False) as cur:
            cur.execute("SELECT source_uri,source_epoch,source_content_rev FROM space_item_sources WHERE account_id=%s",
                        (ctx.account_id,))
            saved, = cur.fetchall()
            assert dict(saved) == {k: evidence[k] for k in saved}
            if state == 'PURGED':
                cur.execute("SELECT content,abstract,overview,metadata FROM context_nodes WHERE owner_space='space:team'")
                tombstone, = cur.fetchall()
                assert all(tombstone[key] == '' for key in ('content', 'abstract', 'overview'))
                assert tombstone['metadata']['state'] == 'PURGED' and 'agfs_content' not in tombstone['metadata']
            cur.execute("SELECT 1 FROM context_nodes WHERE uri=%s", (uri,))
            assert cur.fetchone() is None
        if state == 'PURGED':
            assert importer.preview(path)['shared_spaces']['reason'] == 'target_business_not_empty'
        for mode in ('keyword', 'semantic', 'hybrid'):
            assert not target.get_shared_memory_retrieval(mode).search(
                replace(ctx, user_id='bob'), 'compact', ['team'], mode=mode)['total']


@pytest.mark.parametrize('business_data, error', [
    ('skill-candidate', 'unsupported AGFS business data: candidates'),
    ('tool-result', 'unrecognized AGFS business files'),
])
def test_shared_agfs_rejects_unsupported_business_data(tmp_path, monkeypatch, business_data, error):
    from service.migration.instance import InstanceMigration
    from service.migration.package import PackageError

    with shared_deployment(tmp_path, 'agfs', 'same', monkeypatch) as (services, _, ctx, _, _):
        source, target = map(InstanceMigration, services)
        package = tmp_path / 'clean.tar.gz'
        source.export(package, task='clean-export')
        assert target.preview(package)['shared_spaces']['action'] == 'import'
        ctx = replace(ctx, agent_id='main', session_id='s')
        for service in services:
            if business_data == 'skill-candidate':
                store = service._get_trace_event_store()
                trace_scope = dict(account_id=ctx.account_id, owner_space='user:alice',
                                   agent_id=ctx.agent_id, session_id=ctx.session_id)
                stop = store.insert(**trace_scope, event_id='stop', hook_type='Stop', content={})
                turn = store.finalize_session(**trace_scope, stop_event_index=stop['event_index'])
                store.enqueue_skill_candidate_from_trace(
                    account_id=ctx.account_id, agent_id=ctx.agent_id, session_id=ctx.session_id,
                    turn_id=turn['turn_id'], trace_uri=turn['uri'],
                )
                assert store.list_pending_skill_accounts() == [ctx.account_id]
            else:
                from tests.unit.features.test_tool_result_externalization import _foundation_metadata

                payload = 'persisted tool output'
                metadata = replace(_foundation_metadata(payload), account_id=ctx.account_id,
                                   owner_user_id=ctx.user_id, owner_agent_id=ctx.agent_id,
                                   session_id=ctx.session_id)
                store = service._create_tool_result_store()
                store.write(metadata, payload, ctx)
                assert store.read_all(metadata.artifact_id, ctx.session_id, ctx)[1] == payload

        rejected = tmp_path / 'unsupported.tar.gz'
        with pytest.raises(PackageError, match=error):
            source.export(rejected, task='rejected-export')
        assert not rejected.exists()
        with pytest.raises(PackageError, match=error):
            target.preview(package)


def test_shared_agfs_snapshot_retains_path_error_classification(tmp_path, monkeypatch):
    from fs.agfs_adapter.client import AGFSUnclassifiedError, NativeAGFSHTTPError, rejection_status
    from service.migration.instance import InstanceMigration
    from service.migration.snapshot import SourceSnapshot
    from service.migration.storage import storage

    with shared_deployment(tmp_path, 'agfs', 'same', monkeypatch) as (services, configs, _, _, _):
        cfg = configs[0]
        root = cfg.agfs_mount_prefix
        with storage(cfg) as adapter:
            missing_mount = 'unmounted-' + uuid4().hex
            with pytest.raises(NativeAGFSHTTPError) as missing:
                adapter.files.client.rm(missing_mount)
            assert rejection_status(missing.value) == 404

            adapter.files._mkdir(root + '/not found')
            directory = root + '/dir: permission denied (archive)'
            adapter.files._mkdir(directory)
            adapter.files._write(directory + '/child', b'keep')
            with pytest.raises(AGFSUnclassifiedError, match='directory not empty'):
                adapter.files.client.rm(directory)
            adapter.files._write(root + '/not found/file', b'stored content')
            adapter.files._write(root + '/file: permission denied (archive)', b'stored content')

        migration = InstanceMigration(services[0])
        with SourceSnapshot(migration.gate, 'path-errors', timeout=20).scope():
            with storage(cfg) as adapter:
                assert adapter.files._ls(root + '/missing: permission denied (archive)') == []
                with pytest.raises(AGFSUnclassifiedError, match='not a directory'):
                    adapter.files._ls(root + '/file: permission denied (archive)')
                with pytest.raises(AGFSUnclassifiedError, match='is a directory'):
                    adapter.files._read(root + '/dir: permission denied (archive)')
                with pytest.raises(AGFSUnclassifiedError, match='not a directory'):
                    adapter.files._ls(root + '/not found/file/child')

        invalid_config = replace(cfg, agfs_native_config=str(tmp_path / 'missing-native.yaml'))
        with SourceSnapshot(migration.gate, 'missing-config', timeout=20).scope():
            with storage(invalid_config) as adapter:
                with pytest.raises(AGFSUnclassifiedError, match='missing-native.yaml'):
                    adapter.files._ls(root + '/accounts')


def test_native_memfs_rename_preserves_confirmed_directory_conflict(tmp_path):
    import yaml

    from fs.agfs_adapter.client import NativeAGFSClient, NativeAGFSHTTPError, rejection_status

    library = os.environ.get('AGFS_NATIVE_LIBRARY')
    if not library:
        pytest.skip('AGFS_NATIVE_LIBRARY selects a real native AGFS runtime')
    mount = '/migration-memfs-' + uuid4().hex
    config = tmp_path / 'memfs.yaml'
    config.write_text(yaml.safe_dump({'plugins': {'memfs': {
        'enabled': True, 'path': mount, 'config': {},
    }}}))
    with closing(NativeAGFSClient(library, config)) as client:
        if not hasattr(client.lib, 'AGFS_GetLastErrorWithStatus'):
            pytest.skip('MemFS conflict regression requires the structured native error interface')
        candidate, existing = mount + '/candidate', mount + '/existing'
        client.mkdir(candidate)
        client.mkdir(existing)
        with pytest.raises(NativeAGFSHTTPError) as conflict:
            client.mv(candidate, existing)
        assert rejection_status(conflict.value) == 409
        assert client.stat(candidate)['isDir']
        assert client.stat(existing)['isDir']


def _serve_shared_recovery_browser(cfg, ready, checkpoints, *, port=0, interrupt=False):
    import signal

    from werkzeug.serving import make_server

    from providers import unified_config
    from service.migration.backup_set import BackupSet
    from server.migration_lifecycle import ServiceLifecycle
    from service.migration.instance import InstanceMigration

    # These checkpoints delay or terminate only this isolated HTTP worker.
    if interrupt:
        track = InstanceMigration._track

        def track_until_permissions_commit(self, obj, names, task, *, component, **kwargs):
            tracked = track(self, obj, names, task, component=component, **kwargs)
            if component == 'shared-catalog':
                restore_catalog = tracked.restore_space_catalog

                def crash_after_catalog(*args, **kwargs):
                    restore_catalog(*args, **kwargs)
                    # The tracked operation returned and its durable write permit was released.
                    os.kill(os.getpid(), signal.SIGKILL)

                tracked.restore_space_catalog = crash_after_catalog
            return tracked

        InstanceMigration._track = track_until_permissions_commit
    else:
        restore = BackupSet.restore
        refresh = ServiceLifecycle.refresh

        def pause_at(stage, task):
            path = checkpoints / stage
            path.write_text(task)
            deadline = time.monotonic() + 20
            while not path.with_suffix('.release').exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError(f'browser did not release {stage}')
                time.sleep(.05)

        def pause_recovery(self, *args, **kwargs):
            pause_at('restoring', self.task)
            return restore(self, *args, **kwargs)

        def pause_refresh(self):
            active = self.service._migration_participant.store.status()
            pause_at('refreshing', active['id'])
            return refresh(self)

        BackupSet.restore = pause_recovery
        ServiceLifecycle.refresh = pause_refresh

    unified_config._global_config = cfg
    from server import app

    app._get_service()
    with make_server('127.0.0.1', port, app.app, threaded=True) as server:
        ready.write_text(str(server.server_port))
        server.serve_forever()


@pytest.mark.skipif(not os.environ.get('OGMEM_TEST_BROWSER'), reason='OGMEM_TEST_BROWSER enables live Playwright tests')
def test_web_recovers_after_shared_permissions_are_committed(tmp_path, monkeypatch):
    import json
    import multiprocessing
    import signal
    import subprocess
    from contextlib import ExitStack
    from pathlib import Path

    import psycopg2
    from psycopg2 import sql

    from server.service_factory import close_service
    from service.migration.instance import InstanceMigration
    from service.migration.space_catalog import COLUMNS

    def rows(cfg, table, columns):
        with closing(psycopg2.connect(cfg.sql_connection_string)) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL('SELECT {} FROM {} ORDER BY 1').format(
                sql.SQL(', ').join(map(sql.Identifier, columns)), sql.Identifier(table)))
            return cur.fetchall()

    with shared_deployment(tmp_path, 'agfs', 'same', monkeypatch) as (services, configs, ctx, _, completed):
        repo = services[0].get_space_repository()
        item_id = completed['result']['items'][0]['item_id']
        repo.set_acl(ctx, 'team', {'item_id': item_id, 'mode': 'restricted', 'readers': ['user:bob']},
                     expected_rev=repo.permissions(ctx, 'team')['authz_rev'])
        target = configs[1]
        member_key = services[1].get_key_manager().get_member_key('acme', 'bob')
        assert member_key
        archive = tmp_path / 'team.tar.gz'
        InstanceMigration(services[0]).export(archive, task='browser-source-snapshot')
        for service in services:
            close_service(service)
        services.clear()
        assert all(not rows(target, table, ('space_id',)) for table in COLUMNS)

        script = Path(__file__).resolve().parents[1] / 'e2e' / 'migration_shared_recovery_browser.cjs'
        with ExitStack() as cleanup:
            def start(ready, *, port=0, interrupt=False):
                process = multiprocessing.get_context('spawn').Process(
                    target=_serve_shared_recovery_browser, args=(target, ready, tmp_path),
                    kwargs={'port': port, 'interrupt': interrupt},
                )
                process.start()

                def stop():
                    if process.is_alive():
                        process.terminate()
                        process.join(5)
                    if process.is_alive():
                        process.kill()
                    process.join(5)

                cleanup.callback(stop)
                deadline = time.monotonic() + 20
                while not ready.exists() or not ready.read_text():
                    if not process.is_alive() or time.monotonic() >= deadline:
                        pytest.fail(f'migration HTTP process did not start: exit code {process.exitcode}')
                    time.sleep(.05)
                return process, int(ready.read_text())

            original, port = start(tmp_path / 'ready', interrupt=True)
            restarted = tmp_path / 'restarted'
            with (tmp_path / 'browser.log').open('w+') as log, subprocess.Popen(
                ['node', str(script)], stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, text=True,
            ) as browser:
                try:
                    browser.stdin.write(json.dumps({
                        'baseUrl': f'http://127.0.0.1:{port}', 'rootKey': target.root_api_key,
                        'memberKey': member_key, 'archive': str(archive), 'restarted': str(restarted),
                        'checkpoints': str(tmp_path),
                    }))
                    browser.stdin.close()
                    original.join(40)
                    assert original.exitcode == -signal.SIGKILL
                    assert rows(target, 'space_members', ('principal', 'role')) == [
                        ('user:alice', 'manager'), ('user:bob', 'member')]
                    assert rows(target, 'space_read_acl', ('principal', 'item_id')) == [('user:bob', item_id)]
                    assert rows(target, 'space_items', ('acl_mode',)) == [('restricted',)]
                    start(restarted, port=port)
                    if browser.wait(timeout=60) != 0:
                        log.seek(0)
                        pytest.fail(log.read())
                finally:
                    if browser.poll() is None:
                        browser.kill()

            assert all(not rows(target, table, ('space_id',)) for table in COLUMNS)
            assert not rows(target, 'context_nodes', ('uri',))
            assert ('bob',) in rows(target, 'cp_users', ('user_id',))
