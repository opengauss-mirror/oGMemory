"""Two service processes publishing to the same native openGauss scene index."""

from contextlib import closing
from dataclasses import replace
from multiprocessing import get_context
import threading
import time

import psycopg2
import pytest

from core.tenant_scope import account_fence_key
from fs.sql_adapter import SharedConnectionPool
from providers.lexical_index.native_sql_index import OpenGaussLexicalIndex
from scene.candidate_index import LazySceneIndex, LexicalSceneIndex, SceneIndexRefresh
from scene.sql_store import SQLSceneRepository
from server.sql_control_plane_store import SQLControlPlaneStore
from tests.integration.test_scene_sql_persistence import _scene, _write
from tests.integration.test_scene_sql_persistence import scene_sql as scene_sql


def _delayed_process(dsn, account, ready, resume, results):
    pool = SharedConnectionPool(dsn, pool_size=1, dialect="opengauss")
    repository = SQLSceneRepository(pool)
    projection = LazySceneIndex(
        lambda: OpenGaussLexicalIndex(connection_string=dsn, table_name="scene_native_probe"),
        projection_queue=repository,
    )
    try:
        old = repository.load_snapshot(account, "user:alice")
        ready.set()
        if not resume.wait(30):
            raise TimeoutError("projection writer did not resume")
        projection.search("Release", old, 5)
        results.put("completed")
    finally:
        projection.close()
        pool.close_all()


def test_native_projection_keeps_latest_revision_across_processes(scene_sql):
    pool, fs, repository, _, _, ctx = scene_sql
    if pool.dialect != "opengauss":
        pytest.skip("native BM25 acceptance runs on openGauss")
    memory = _write(fs, ctx, "projection")
    initial = repository.load_snapshot(ctx.account_id, "user:alice")
    old = replace(initial, revision=1, scenes=(_scene("release", memory),))
    assert repository.compare_and_swap(initial, old)
    runtime = get_context("spawn")
    ready, resume, results = runtime.Event(), runtime.Event(), runtime.Queue()
    delayed = runtime.Process(target=_delayed_process,
                              args=(pool.connection_string, ctx.account_id, ready, resume, results))
    native = OpenGaussLexicalIndex(connection_string=pool.connection_string, table_name="scene_native_probe")
    current = LazySceneIndex(lambda: native, projection_queue=repository)
    delayed.start()
    try:
        assert ready.wait(30)
        latest = replace(old, revision=2, scenes=(replace(old.scenes[0], version=2),))
        assert repository.compare_and_swap(old, latest)
        SceneIndexRefresh(repository, current)()
        resume.set()
        assert results.get(timeout=30) == "completed"
        delayed.join(30)
        assert delayed.exitcode == 0
        assert current.search("Release", latest, 5) == ["release"]
        assert list(repository.pending_projections()) == []
    finally:
        resume.set()
        delayed.join(30)
        if delayed.is_alive():
            delayed.terminate()
            delayed.join(10)
        current.close()
        results.close()


@pytest.mark.parametrize("with_records", [True, False], ids=["stage_and_publish", "publish_empty"])
def test_scene_projection_reuses_outer_account_fence_under_concurrent_freeze(scene_sql, with_records):
    pool, fs, repository, _, _, ctx = scene_sql
    if pool.dialect != "opengauss":
        pytest.skip("native BM25 acceptance runs on openGauss")
    cp = SQLControlPlaneStore(pool=pool, control_plane_only=True)
    cp.create_account_with_admin(ctx.account_id, ctx.user_id, "key-" + ctx.account_id)
    memory = _write(fs, ctx, "fence")
    initial = repository.load_snapshot(ctx.account_id, "user:alice")
    scenes = (_scene("release", memory),) if with_records else ()
    target = replace(initial, revision=1, scenes=scenes)
    assert repository.compare_and_swap(initial, target)

    native = OpenGaussLexicalIndex(
        connection_string=pool.connection_string,
        table_name="scene_fence_probe",
        operation_timeout_ms=3000,
    )
    scene_index = LexicalSceneIndex(native)
    entered = threading.Event()
    freeze_errors = []

    def freeze_account():
        entered.wait(10)
        try:
            with closing(psycopg2.connect(pool.connection_string)) as conn, conn, conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (account_fence_key(ctx.account_id),))
                cur.execute("UPDATE cp_accounts SET status='suspended' WHERE account_id=%s", (ctx.account_id,))
        except Exception as exc:
            freeze_errors.append(exc)

    def publish_after_freeze_queues(snapshot):
        entered.set()
        queued = False
        with psycopg2.connect(pool.connection_string) as observer, observer.cursor() as cur:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                cur.execute("SELECT 1 FROM pg_locks WHERE locktype='advisory' AND granted=false")
                if cur.fetchone():
                    queued = True
                    break
                time.sleep(0.05)
        assert queued, "expected concurrent freeze to queue behind the outer account fence"
        scene_index.publish(snapshot)

    freezer = threading.Thread(target=freeze_account, daemon=True)
    freezer.start()
    try:
        assert repository.publish_projection(target, publish_after_freeze_queues) is True
        freezer.join(10)
        assert not freezer.is_alive()
        assert freeze_errors == []
    finally:
        native.close()


@pytest.mark.parametrize("restarted", [False, True], ids=["initialized", "restarted"])
def test_tenant_purge_cleans_separate_schema_scene_lexical_index(scene_sql, restarted):
    from uuid import uuid4
    from psycopg2 import sql as psql
    from psycopg2.extensions import make_dsn
    from core.lexical import LexicalRecord
    from core.models import RequestContext, Role
    from core.tenant_scope import DBTenantScope, tenant_scope
    from providers.embedder.mock_embedder import MockEmbedder
    from providers.llm.mock_llm import MockLLM
    from providers.unified_config import OgMemConfig
    from server.memory_service import MemoryService

    pool, _, _, _, _, _ = scene_sql
    if pool.dialect != "opengauss":
        pytest.skip("native BM25 acceptance runs on openGauss")

    lex_schema = "scene_lex_sep_" + uuid4().hex[:12]
    control = psycopg2.connect(pool.connection_string)
    control.autocommit = True
    try:
        with control.cursor() as cur:
            cur.execute(psql.SQL("CREATE SCHEMA {}").format(psql.Identifier(lex_schema)))
        lex_dsn = make_dsn(pool.connection_string, options=f"-c search_path={lex_schema},public")

        def make_cfg():
            return OgMemConfig(
                provider="mock",
                storage_backend="sql",
                sql_dialect="opengauss",
                sql_connection_string=pool.connection_string,
                role_control_enabled=True,
                root_api_key="root-secret",
                tenancy_enforce_db_isolation=False,
                vector_db_type="memory",
                opengauss_dimension=3,
                retrieval_hybrid_enabled=True,
                retrieval_lexical_provider="opengauss_native",
                retrieval_lexical_options={"connection_string": lex_dsn},
                scene_enabled=True,
                scene_generation_enabled=False,
                scene_retrieval_enabled=True,
            )

        purge_acct = "scene-purge-" + uuid4().hex[:8]
        keep_acct = "scene-keep-" + uuid4().hex[:8]

        services = []

        def new_service():
            svc = MemoryService(make_cfg())
            svc._embedder = MockEmbedder(dimension=3)
            svc._llm = MockLLM()
            services.append(svc)
            return svc

        try:
            svc = new_service()
            for acct in (keep_acct, purge_acct):
                svc.get_key_manager().create_account(acct, "alice")
                acct_ctx = RequestContext(acct, "alice", "", "sess", "trace")
                with tenant_scope(DBTenantScope.from_context(acct_ctx)):
                    memory = _write(svc._get_context_fs(), acct_ctx, "purge")
                    svc._get_shared_projection_index()
                    svc._lexical_index.upsert_many([
                        LexicalRecord(f"{acct}-m1", memory.uri, 2, "Main memory", acct, "user:alice", {"context_type": "MEMORY"})
                    ])
                    svc._ensure_scene_runtime()
                    repo = svc._scene_source.repository
                    initial = repo.load_snapshot(acct, "user:alice")
                    updated = replace(initial, revision=1, scenes=(_scene("release", memory),))
                    assert repo.compare_and_swap(initial, updated)
                    svc._scene_source.candidate_index.publish(updated)
                    native = svc._scene_source.candidate_index._index.index
                    rebuild_id = native.begin_rebuild()
                    staged = LexicalRecord(
                        f"{acct}/user:alice/release", f"{acct}/user:alice/release", 0,
                        "Staged scene summary", acct, "user:alice",
                        {"scene_id": "release", "scene_version": 1, "context_type": "SCENE"},
                    )
                    native._stage_rebuild_batch(rebuild_id, [native._prepare_record(staged)])

            target_svc = svc
            if restarted:
                svc.shutdown(join_timeout=5)
                services.remove(svc)
                target_svc = new_service()
                assert target_svc._scene_source is None
                assert target_svc._scene_manager is None

            purge = target_svc.get_tenant_purge_service()
            purge.close()
            root_ctx = RequestContext(purge_acct, "root", "", "http", str(uuid4()), role=Role.ROOT)
            purge.request(root_ctx, purge_acct)
            assert purge.run_once(purge_acct) is True
            status = purge.status(root_ctx, purge_acct)
            assert status["status"] == "completed", status
            assert status["receipt"]["indexes"]["result"]["lexical"] == 1
            assert status["receipt"]["indexes"]["result"]["scene_lexical"] == 1
            if restarted:
                assert target_svc._scene_manager is None
        finally:
            for item in services:
                item.shutdown(join_timeout=5)

        with psycopg2.connect(lex_dsn) as check_conn, check_conn.cursor() as cur:
            for table in (
                "lexical_index_opengauss_native_docs",
                "scene_lexical_v1_docs",
                "scene_lexical_v1_rebuild_docs",
                "scene_lexical_v1_scope_epochs",
                "scene_lexical_v1_scope_tombstones",
                "scene_lexical_v1_tombstones",
            ):
                cur.execute(f"SELECT COUNT(*) FROM {table} WHERE account_id=%s", (purge_acct,))
                assert cur.fetchone()[0] == 0, f"leaked rows in {table}"
            for table in (
                "lexical_index_opengauss_native_docs",
                "scene_lexical_v1_docs",
                "scene_lexical_v1_rebuild_docs",
                "scene_lexical_v1_scope_epochs",
            ):
                cur.execute(f"SELECT COUNT(*) FROM {table} WHERE account_id=%s", (keep_acct,))
                assert cur.fetchone()[0] == 1, f"keep account affected in {table}"
            cur.execute("SELECT COUNT(*) FROM scene_lexical_v1_rebuilds")
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT record_count FROM scene_lexical_v1_metadata WHERE singleton=1")
            assert cur.fetchone()[0] == 1
    finally:
        with control.cursor() as cur:
            cur.execute(psql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(psql.Identifier(lex_schema)))
        control.close()


def test_independent_lexical_schema_initializes_with_matching_owner_dsn():
    import os
    from uuid import uuid4
    from psycopg2 import sql as psql
    from psycopg2.extensions import make_dsn
    from providers.lexical_index.factory import create_lexical_index
    from providers.unified_config import OgMemConfig
    from server.memory_service import MemoryService

    app_dsn = os.environ.get("TEST_TENANT_APP_DSN")
    owner_dsn = os.environ.get("TEST_TENANT_OWNER_DSN")
    worker_dsn = os.environ.get("TEST_TENANT_WORKER_DSN")
    if not all((app_dsn, owner_dsn, worker_dsn)):
        pytest.skip("Three isolated SQL role DSNs select this scenario")
    if os.environ.get("TEST_TENANT_SQL_DIALECT", "opengauss") != "opengauss":
        pytest.skip("native BM25 acceptance runs on openGauss")

    main_ns = "lex_main_" + uuid4().hex[:10]
    lex_ns = "lex_sep_" + uuid4().hex[:10]
    with closing(psycopg2.connect(owner_dsn)) as owner, owner, owner.cursor() as cur:
        cur.execute(psql.SQL("CREATE SCHEMA {}").format(psql.Identifier(main_ns)))
        cur.execute(psql.SQL("CREATE SCHEMA {}").format(psql.Identifier(lex_ns)))
    try:
        main_app = make_dsn(app_dsn, options=f"-c search_path={main_ns},public")
        main_owner = make_dsn(owner_dsn, options=f"-c search_path={main_ns},public")
        main_worker = make_dsn(worker_dsn, options=f"-c search_path={main_ns},public")
        lex_app = make_dsn(app_dsn, options=f"-c search_path={lex_ns},public")
        lex_owner = make_dsn(owner_dsn, options=f"-c search_path={lex_ns},public")

        good_cfg = OgMemConfig(
            provider="mock", storage_backend="sql", sql_dialect="opengauss",
            sql_connection_string=main_app, sql_schema_connection_string=main_owner,
            sql_worker_connection_string=main_worker,
            role_control_enabled=True, root_api_key="root-secret",
            tenancy_enforce_db_isolation=True, vector_db_type="memory",
            retrieval_hybrid_enabled=True, retrieval_lexical_provider="opengauss_native",
            retrieval_lexical_options={"connection_string": lex_app, "schema_connection_string": lex_owner},
            scene_enabled=True, scene_generation_enabled=False,
        )
        svc = MemoryService(good_cfg)
        main_idx = scene_idx = None
        try:
            main_idx = create_lexical_index(good_cfg)
            scene_idx = create_lexical_index(svc._scene_lexical_config())
            assert main_idx.health()["available"] is True
            assert scene_idx.health()["available"] is True
        finally:
            if scene_idx is not None:
                scene_idx.close()
            if main_idx is not None:
                main_idx.close()
            svc.shutdown(join_timeout=5)

        with closing(psycopg2.connect(owner_dsn)) as check, check, check.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM pg_tables WHERE schemaname=%s", (main_ns,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT COUNT(*) FROM pg_tables WHERE schemaname=%s", (lex_ns,))
            assert cur.fetchone()[0] == 16

    finally:
        with closing(psycopg2.connect(owner_dsn)) as owner, owner, owner.cursor() as cur:
            cur.execute(psql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(psql.Identifier(main_ns)))
            cur.execute(psql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(psql.Identifier(lex_ns)))


@pytest.mark.parametrize("preinitialized", [True, False], ids=["initialized", "uninitialized_first_search"])
def test_tenant_purge_and_scene_publish_do_not_deadlock_under_concurrent_fence(scene_sql, preinitialized):
    from uuid import uuid4

    from core.models import RequestContext, Role
    from core.tenant_scope import DBTenantScope, tenant_scope
    from fs.sql_adapter.tenant_fence import AccountFenceBusyError
    from providers.embedder.mock_embedder import MockEmbedder
    from providers.llm.mock_llm import MockLLM
    from providers.unified_config import OgMemConfig
    from server.memory_service import MemoryService
    from server.tenant_purge import TenantPurgeService

    pool, _, _, _, _, _ = scene_sql
    if pool.dialect != "opengauss":
        pytest.skip("native BM25 acceptance runs on openGauss")

    cfg = OgMemConfig(
        provider="mock",
        storage_backend="sql",
        sql_dialect="opengauss",
        sql_connection_string=pool.connection_string,
        role_control_enabled=True,
        root_api_key="root-secret",
        tenancy_enforce_db_isolation=False,
        vector_db_type="memory",
        opengauss_dimension=3,
        retrieval_hybrid_enabled=True,
        retrieval_lexical_provider="opengauss_native",
        retrieval_lexical_options={"table_name": "main_lex_deadlock"},
        scene_enabled=True,
        scene_generation_enabled=False,
        scene_retrieval_enabled=True,
    )
    svc = MemoryService(cfg)
    svc._embedder = MockEmbedder(dimension=3)
    svc._llm = MockLLM()
    purge_acct = "deadlock-purge-" + uuid4().hex[:8]
    other_acct = "deadlock-other-" + uuid4().hex[:8]
    try:
        for acct in (purge_acct, other_acct):
            svc.get_key_manager().create_account(acct, "alice")
            acct_ctx = RequestContext(acct, "alice", "", "sess", "trace")
            with tenant_scope(DBTenantScope.from_context(acct_ctx)):
                memory = _write(svc._get_context_fs(), acct_ctx, "deadlock")
                svc._ensure_scene_runtime()
                repo = svc._scene_source.repository
                initial = repo.load_snapshot(acct, "user:alice")
                v1 = replace(initial, revision=1, scenes=(_scene("release", memory),))
                assert repo.compare_and_swap(initial, v1)
                if preinitialized:
                    svc._scene_source.candidate_index.publish(v1)
                    if acct == purge_acct:
                        v2 = replace(v1, revision=2, scenes=(replace(v1.scenes[0], version=2),))
                        assert repo.compare_and_swap(v1, v2)

        repo = svc._scene_source.repository
        cand = svc._scene_source.candidate_index
        assert cand.initialized is preinitialized
        detached = [snap for snap in repo.pending_projections() if snap.account_id == purge_acct]
        assert len(detached) == 1
        other_snap = repo.load_snapshot(other_acct, "user:alice")

        fence_held = threading.Event()
        publish_finished = threading.Event()

        def gated_external(account_id):
            fence_held.set()
            publish_finished.wait(5)
            return {}

        purge = TenantPurgeService(
            svc._get_worker_sql_pool(),
            svc.get_key_manager(),
            svc.get_audit_service(),
            cleanup_external=gated_external,
            cleanup_indexes=svc._purge_tenant_indexes,
            cleanup_cache=svc._purge_tenant_cache,
        )
        root_ctx = RequestContext(purge_acct, "root", "", "http", str(uuid4()), role=Role.ROOT)
        purge.request(root_ctx, purge_acct)

        publish_exc = []

        def run_publish():
            fence_held.wait(5)
            try:
                if preinitialized:
                    cand.publish(detached[0])
                else:
                    purge_ctx = RequestContext(purge_acct, "alice", "", "sess", "trace")
                    with tenant_scope(DBTenantScope.from_context(purge_ctx)):
                        cand.search("Release", detached[0], 5)
            except Exception as exc:
                publish_exc.append(exc)
            finally:
                publish_finished.set()

        t_pub = threading.Thread(target=run_publish, daemon=True)
        t_pub.start()
        assert purge.run_once(purge_acct) is True
        t_pub.join(5)
        assert not t_pub.is_alive()
        assert len(publish_exc) == 1 and isinstance(publish_exc[0], AccountFenceBusyError)
        assert purge.status(root_ctx, purge_acct)["status"] == "completed"

        other_ctx = RequestContext(other_acct, "alice", "", "sess", "trace")
        with tenant_scope(DBTenantScope.from_context(other_ctx)):
            assert cand.search("Release", other_snap, 5) == ["release"]
    finally:
        svc.shutdown(join_timeout=5)
