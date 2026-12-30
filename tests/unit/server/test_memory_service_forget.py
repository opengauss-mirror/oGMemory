from __future__ import annotations

import pytest

from core.errors import NodeNotFoundError
from core.models import ContextNode, RequestContext, Role
from providers.unified_config import OgMemConfig
from server.auth import AuthorizationError
from server.memory_service import MemoryService


class _FakeContextFS:
    def __init__(self, nodes):
        self.nodes = {node.uri: node for node in nodes}
        self.archived = []

    def read_node(self, uri, ctx):
        if uri not in self.nodes:
            raise NodeNotFoundError(uri)
        return self.nodes[uri]

    def archive_node(self, uri, ctx):
        self.read_node(uri, ctx)
        self.archived.append(uri)
        self.nodes[uri].metadata["status"] = "ARCHIVED"

    def write_node(self, node, ctx):
        self.nodes[node.uri] = node
        self.nodes[node.uri].metadata["status"] = "ACTIVE"


class _FakeEvent:
    event_id = "evt-1"


class _FakeOutbox:
    def __init__(self):
        self.archived = []

    def register_archive(self, uri, ctx):
        self.archived.append((uri, ctx))
        return _FakeEvent()


class _FailingOutbox(_FakeOutbox):
    def register_archive(self, uri, ctx):
        super().register_archive(uri, ctx)
        raise RuntimeError("outbox unavailable")


class _FakeAudit:
    def __init__(self):
        self.records = []

    def record(self, account_id, **kwargs):
        self.records.append({"account_id": account_id, **kwargs})


def _ctx(*, role=Role.MEMBER, agent_id="bot") -> RequestContext:
    return RequestContext(
        account_id="acct-1",
        user_id="alice",
        agent_id=agent_id,
        session_id="s1",
        trace_id="t1",
        role=role,
    )


def _node(uri, *, category="preference", owner_space="user:alice"):
    return ContextNode(
        uri=uri,
        context_type="MEMORY",
        category=category,
        level=0,
        owner_space=owner_space,
        abstract="abstract",
        overview="overview",
        content="content",
        metadata={},
    )


def _service(fs, outbox=None, audit=None):
    service = MemoryService(config=OgMemConfig())
    service._get_context_fs = lambda: fs
    service._get_outbox_store = lambda _fs: outbox
    service.get_audit_service = lambda: audit or _FakeAudit()
    return service


def test_forget_memory_archives_registers_outbox_and_audit():
    uri = "ctx://acct-1/users/alice/memories/preferences/coding_style"
    fs = _FakeContextFS([_node(uri)])
    outbox = _FakeOutbox()
    audit = _FakeAudit()
    service = _service(fs, outbox=outbox, audit=audit)

    payload = service.forget_memory(
        uri,
        _ctx(),
        external_uri="ogmemory://memories/preference/coding_style",
        reason="stale",
        client_request_id="req-1",
    )

    assert payload["ok"] is True
    assert payload["mode"] == "archive"
    assert fs.archived == [uri]
    assert outbox.archived[0][0] == uri
    assert audit.records[0]["action"] == "mcp.delete_memory"
    assert audit.records[0]["details"]["reason"] == "stale"
    assert audit.records[0]["details"]["client_request_id"] == "req-1"


def test_forget_memory_restores_node_when_outbox_registration_fails():
    uri = "ctx://acct-1/users/alice/memories/preferences/coding_style"
    node = _node(uri)
    fs = _FakeContextFS([node])
    service = _service(fs, outbox=_FailingOutbox())

    with pytest.raises(RuntimeError, match="outbox unavailable"):
        service.forget_memory(uri, _ctx())

    assert fs.archived == [uri]
    assert fs.nodes[uri].metadata["status"] == "ACTIVE"


def test_forget_memory_rejects_profile():
    uri = "ctx://acct-1/users/alice/memories/profile"
    service = _service(_FakeContextFS([_node(uri, category="profile")]))

    with pytest.raises(AuthorizationError, match="profile memory"):
        service.forget_memory(uri, _ctx())


def test_forget_memory_requires_admin_for_agent_scoped_memory():
    uri = "ctx://acct-1/agents/bot/memories/tools/grep"
    service = _service(_FakeContextFS([_node(uri, category="tool", owner_space="agent:bot")]))

    with pytest.raises(AuthorizationError, match="agent-scoped"):
        service.forget_memory(uri, _ctx(role=Role.MEMBER))


def test_forget_memory_allows_admin_for_agent_scoped_memory():
    uri = "ctx://acct-1/agents/bot/memories/tools/grep"
    fs = _FakeContextFS([_node(uri, category="tool", owner_space="agent:bot")])
    service = _service(fs)

    payload = service.forget_memory(uri, _ctx(role=Role.ADMIN))

    assert payload["deleted"] is True
    assert fs.archived == [uri]


def _write_memory(fs, store, ctx, operation_id="forget-test", content="The receiver was repaired."):
    from commit.write_receipts import receipt_projection
    from service.api import MemoryWriteAPI
    from tests.unit.commit.test_memory_identity import memory
    from tests.unit.server.test_extraction_batch_recovery import NoModel

    writer = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    candidate = memory("receiver", content=content, write_operation_id=operation_id)
    plan = writer._writer.write_candidate(candidate, ctx)
    node = fs.read_node(plan.target_uri, ctx)
    if operation_id:
        event_id = receipt_projection(node, operation_id)["event_id"]
        assert store.get_event_status(node.uri, event_id) == "PENDING"
    return node


@pytest.mark.parametrize("dreaming", [False, True])
def test_agfs_forget_rollback_preserves_bound_memory(dreaming, monkeypatch):
    import json
    from concurrent.futures import ThreadPoolExecutor

    from commit.write_receipts import projection_receipts
    from fs.agfs_adapter import agfs_context_fs
    from tests.unit.commit.test_request_outbox_events import make_runtime, memory_node, request_context

    client, fs, store = make_runtime()
    fs.dreaming_enabled = dreaming
    ctx = request_context()
    node = _write_memory(fs, store, ctx)
    path = fs._uri_to_agfs_path(node.uri) + fs.FILE_META
    meta = json.loads(client.read(path))

    def try_claim():
        with store.processing_lock(node.uri):
            pytest.fail("the provisional archive must not be visible to recovery")

    def fail_archive(*args):
        from core.errors import ConcurrentModificationError

        with ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises((ConcurrentModificationError, TimeoutError)):
                pool.submit(try_claim).result(timeout=5)
        raise OSError("archive unavailable")

    def check_delete_excluded(target, data):
        if target == path and json.loads(data)["status"] == "ACTIVE":
            # The archive was validated. Deletion must still wait for the swap.
            with ThreadPoolExecutor(max_workers=1) as pool:
                with pytest.raises(TimeoutError, match="timed out acquiring"):
                    pool.submit(fs.delete_node, node.uri, ctx).result(timeout=5)

    monkeypatch.setattr(agfs_context_fs, "_MEMORY_IDENTITY_LOCK_TIMEOUT_SECONDS", 0)
    client.before_write = check_delete_excluded
    register = store.register_archive
    store.register_archive = fail_archive
    service = _service(fs, store)
    with pytest.raises(OSError, match="archive unavailable"):
        service.forget_memory(node.uri, ctx)
    client.before_write = None
    assert json.loads(client.read(path)) == meta
    assert fs.read_node(node.uri, ctx).content == node.content
    store.register_archive = register
    forgotten = service.forget_memory(node.uri, ctx)
    assert forgotten["deleted"]
    assert store.get_event_status(node.uri, forgotten["outbox_event_id"]) == "PENDING"
    assert not any(".outbox-processing-" in path for path in client.directories)
    fs.delete_node(node.uri, ctx)
    replacement = memory_node(ctx, text="Replacement.")
    replacement.uri = node.uri
    fs.write_node(replacement, ctx)
    current = fs.read_node(node.uri, ctx)
    assert current.content == replacement.content
    assert not projection_receipts(current.metadata)


def test_agfs_archive_guard_rechecks_receipts_through_wrapped_backends():
    from commit.memory_archive import archive_memory
    from core.errors import ConcurrentModificationError
    from tests.unit.commit.test_request_outbox_events import make_runtime, request_context

    class Wrapper:
        def __init__(self, target):
            self.target = target

        def __getattr__(self, name):
            return getattr(self.target, name)

    _, fs, store = make_runtime()
    ctx = request_context()
    original = _write_memory(fs, store, ctx)
    fs.delete_node(original.uri, ctx)
    replacement = _write_memory(fs, store, ctx, "replacement")
    assert replacement.uri == original.uri
    with pytest.raises(ConcurrentModificationError):
        archive_memory(Wrapper(fs), Wrapper(store), original, ctx)
    assert fs.read_node(original.uri, ctx).metadata == replacement.metadata


@pytest.mark.parametrize("bound", [False, True])
def test_forget_does_not_restore_active_memory_when_archive_publish_is_unconfirmed(bound, monkeypatch):
    import json
    from pathlib import PurePosixPath
    from unittest.mock import Mock

    from commit.outbox_store import OutboxPublishOutcomeUnknownError
    from index.outbox_worker import OutboxWorker
    from tests.unit.commit.test_request_outbox_events import make_runtime, memory_node, request_context

    client, fs, store = make_runtime()
    ctx = request_context()
    if bound:
        node = _write_memory(fs, store, ctx)
    else:
        node = memory_node(ctx)
        fs.write_node(node, ctx)
    path = fs._uri_to_agfs_path(node.uri) + fs.FILE_META

    move, read = client.mv, client.read
    published = None

    def lose_ack(src, dst):
        nonlocal published
        move(src, dst)
        if PurePosixPath(src).name.startswith(".tmp_"):
            published = dst
            raise TimeoutError("rename response lost")

    def fail_confirmation(target):
        if target == published:
            raise TimeoutError("confirmation unavailable")
        return read(target)

    with monkeypatch.context() as patch:
        patch.setattr(client, "mv", lose_ack)
        patch.setattr(client, "read", fail_confirmation)
        with pytest.raises(OutboxPublishOutcomeUnknownError):
            _service(fs, store).forget_memory(node.uri, ctx)

    event_id = PurePosixPath(published).stem
    [(_, event)] = store.list_pending_events([(node.uri, event_id)])
    index = Mock()
    worker = OutboxWorker(index, None, fs=fs)
    assert worker.process_event(event, ctx).success
    index.delete.assert_called_once()
    assert json.loads(client.read(path))["status"] == "ARCHIVED"


@pytest.mark.parametrize("dreaming", [False, True])
def test_forget_rejects_unbound_snapshot_after_concurrent_bound_merge(dreaming, monkeypatch):
    from commit.write_receipts import projection_receipts
    from core.errors import ConcurrentModificationError
    from tests.unit.commit.test_request_outbox_events import make_runtime, request_context

    _, fs, store = make_runtime()
    fs.dreaming_enabled = dreaming
    ctx = request_context()
    original = _write_memory(fs, store, ctx, operation_id="")
    assert not projection_receipts(original.metadata)
    read = fs.read_node
    updated = None

    def read_then_merge(uri, context):
        nonlocal updated
        snapshot = read(uri, context)
        monkeypatch.setattr(fs, "read_node", read)
        updated = _write_memory(fs, store, ctx, "concurrent", "New repair details.")
        return snapshot

    monkeypatch.setattr(fs, "read_node", read_then_merge)
    with pytest.raises(ConcurrentModificationError):
        _service(fs, store).forget_memory(original.uri, ctx)
    current = read(original.uri, ctx)
    assert updated.uri == original.uri
    assert current.content == updated.content
    assert current.metadata == updated.metadata
    assert "concurrent" in projection_receipts(current.metadata)


@pytest.mark.parametrize("dreaming,first,second", [
    (True, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
    (False, 1700000000, 1700000001),
])
def test_forget_rejects_recreated_unbound_memory(dreaming, first, second):
    from commit.memory_archive import archive_memory
    from commit.write_receipts import projection_receipts
    from core.dreaming_evidence import node_created_at
    from core.errors import ConcurrentModificationError
    from tests.unit.commit.test_request_outbox_events import make_runtime, memory_node, request_context

    _, fs, store = make_runtime()
    fs.dreaming_enabled = dreaming
    ctx = request_context()

    def create(text, created_at):
        node = memory_node(ctx, text=text)
        node.metadata["created_at"] = created_at
        fs.write_node(node, ctx)
        return fs.read_node(node.uri, ctx)

    original = create("Original", first)
    fs.delete_node(original.uri, ctx)
    replacement = create("Replacement", second)
    assert original.uri == replacement.uri
    assert original.metadata["version"] == replacement.metadata["version"]
    assert original.metadata["created_at"] == first
    assert replacement.metadata["created_at"] == second
    assert not projection_receipts(original.metadata)
    assert not projection_receipts(replacement.metadata)
    if dreaming:
        assert node_created_at(original.metadata) != node_created_at(replacement.metadata)
    else:
        assert node_created_at(original.metadata) == node_created_at(replacement.metadata) == ""

    with pytest.raises(ConcurrentModificationError):
        archive_memory(fs, store, original, ctx)
    assert fs.read_node(original.uri, ctx).content == replacement.content
    assert _service(fs, store).forget_memory(replacement.uri, ctx)["deleted"]
