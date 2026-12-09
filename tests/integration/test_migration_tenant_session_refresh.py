import json
import os
import uuid
from contextlib import ExitStack

import pytest

from core.models import RequestContext
from core.tenant_scope import DBTenantScope, tenant_scope
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService
from server.service_factory import close_service, create_service
from service.migration.instance import InstanceMigration
from session.session_state import SessionState
from tests.migration_support import write_described_package
from tests.unit.service.migration.test_engine import node


@pytest.mark.integration
@pytest.mark.skipif(not os.getenv("MIGRATION_TEST_AGFS_URL"), reason="isolated AGFS required")
def test_successful_import_reloads_tenant_session_from_durable_state(tmp_path, monkeypatch):
    cfg = OgMemConfig(
        provider="mock", storage_backend="agfs", retrieval_mode="vector_free",
        retrieval_lexical_provider="none", skill_sedimentation_enabled=False,
        role_control_enabled=True, root_api_key="test-root", account_id="default",
        agfs_base_url=os.environ["MIGRATION_TEST_AGFS_URL"],
        agfs_mount_prefix=f"/local/session-refresh-{uuid.uuid4().hex}",
        migration_workspace=str(tmp_path / "gate"),
    )
    monkeypatch.setattr(MemoryService, "start_extraction_recovery", lambda self: None)
    ctx = RequestContext("acme", "alice", "main", "session1", "test")
    package = tmp_path / "memories.tar.gz"
    record = node()
    write_described_package(package, {"nodes": [record], "archives": [], "relations": []},
                            source_backend="agfs", source_version="test", vector_backend="none")
    with ExitStack() as stack:
        reader = create_service(cfg)
        stack.callback(close_service, reader)
        writer = create_service(cfg)
        stack.callback(close_service, writer)
        with tenant_scope(DBTenantScope.from_context(ctx)):
            for service, content in ((reader, "first message"), (writer, "second message")):
                service.add_session_message({"sessionId": ctx.session_id, "content": content, "_ctx": ctx})
            uri = SessionState.state_uri(ctx.account_id, ctx.session_id)
            durable = json.loads(writer._get_context_fs().read_node(uri, ctx).content)
            expected = [message["content"] for message in durable["buffer_messages"]]
            assert expected == ["first message", "second message"]
        outcome = InstanceMigration(reader).merge(package, task="import-memory")
        assert outcome["phase"] == "succeeded"
        with tenant_scope(DBTenantScope.from_context(ctx)):
            assert reader._get_context_fs().read_node(record["uri"], ctx).content == record["content"]
            buffer = reader.get_session_manager().get_or_create(ctx.session_id, ctx)
            assert [message.content for message in buffer.messages] == expected
