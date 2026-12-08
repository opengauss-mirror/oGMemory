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
