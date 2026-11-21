import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from commit.dreaming import review
from core.models import ContextNode, RequestContext
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService


@pytest.mark.parametrize("scope,owner", [("users", "alice"), ("agents", "atlas")])
def test_shared_agfs_private_memory_is_reviewed_and_swept(scope, owner, monkeypatch):
    dsn, agfs = os.environ.get("OGMEM_TEST_SQL_DSN"), os.environ.get("AGFS_BASE_URL")
    if not dsn or not agfs:
        pytest.skip("OGMEM_TEST_SQL_DSN and AGFS_BASE_URL select isolated integration services")
    monkeypatch.setenv("OGMEM_DREAMING_ENABLED", "true")
    now = datetime.now(UTC)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr("commit.dreaming.datetime", Clock)
    ctx = RequestContext("dream-bridge-" + uuid4().hex[:12], "alice", "atlas", "session", "request")
    service = MemoryService(OgMemConfig(
        storage_backend="agfs", shared_spaces_enabled=True, sql_connection_string=dsn,
        sql_dialect="postgresql", agfs_base_url=agfs, role_control_enabled=True,
        agfs_mount_prefix=f"/local/{ctx.account_id}",
        root_api_key="isolated-test-root", provider="mock", embedding_provider="mock",
        vector_db_type="memory", index_workers=0, scene_enabled=False, directory_summary_enabled=False,
    ))
    try:
        fs = service._get_context_fs()
        uri = f"ctx://{ctx.account_id}/{scope}/{owner}/memories/preferences/report"
        fs.write_node(ContextNode(uri, "MEMORY", "preference", 4, f"{scope[:-1]}:{owner}",
            "English report", "English report", "Write the weekly report in English.",
            {"_expected_version": 0}), ctx)
        worker = service._create_outbox_worker(fs)
        assert fs.dreaming_enabled and worker._dreaming is not None
        assert service.drain_outbox_sync(ctx.account_id)["failed"] == 0
        stored = fs.read_node(uri, ctx)
        assert stored.metadata["dreaming_review"]["version"] == stored.metadata["version"]
        assert stored.metadata["agfs_content"]["uri"] == uri
        service._dreaming_access.record_hits([uri], ctx)
        restarted = MemoryService(service._cfg)
        try:
            assert restarted._dreaming_access.get_stats(uri, ctx)["hit_count_30d"] == 1
            assert fs.read_node(uri, ctx).metadata["version"] == stored.metadata["version"]
        finally:
            restarted.shutdown()

        yesterday = now - timedelta(days=1)
        fs.record_dreaming_review(stored, ctx, review(stored, yesterday))
        worker.sweep_dreaming([ctx.account_id])
        assert service.drain_outbox_sync(ctx.account_id)["failed"] == 0
        current = fs.read_node(uri, ctx)
        assert current.content == stored.content
        assert current.metadata["dreaming_review"]["lifecycle"]["last_heat_day"] == now.date().isoformat()
    finally:
        service.shutdown()
