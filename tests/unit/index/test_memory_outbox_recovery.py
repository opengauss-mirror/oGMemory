"""AGFS publication failures at the ordinary memory API boundary."""

from unittest.mock import Mock

import pytest

from commit.outbox_scope import capture_outbox_events, current_outbox_events
from commit.outbox_store import OutboxStore
from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
from index.index_record_builder import build_index_records
from index.outbox_worker import OutboxWorker
from providers.embedder.mock_embedder import MockEmbedder
from providers.vector_index.in_memory_index import InMemoryVectorIndex
from service.api import MemoryWriteAPI
from tests.unit.commit.test_memory_identity import memory
from tests.unit.commit.test_request_outbox_events import make_runtime, request_context
from tests.unit.server.test_extraction_batch_recovery import NoModel


@pytest.mark.parametrize("merge", [False, True])
@capture_outbox_events
def test_registration_failure_recovers_once_after_restart(merge):
    client, fs, store = make_runtime()
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    index = InMemoryVectorIndex(dimension=16)
    if merge:
        api.write_memory(memory("receiver", content="Receiver delivered."), ctx)
        worker = OutboxWorker(index, MockEmbedder(16), fs=fs)
        assert worker.run_once(store, [ctx.account_id])["succeeded"] == 1

    store.persist_event = Mock(side_effect=OSError("registration unavailable"))
    result = api.write_memory(memory("receiver", content="Receiver repaired."), ctx)
    uri = result["target_uri"]
    node = fs.read_node(uri, ctx)
    assert "Receiver repaired." in node.content
    assert node.metadata["version"] == 1 + int(merge)
    assert result["merged_fields"]["status"] == "index_pending"
    event_id = store.persist_event.call_args.args[0].event_id
    assert current_outbox_events()[-1] == (uri, event_id)
    assert store.get_event_status(uri, event_id) is None
    assert store.count_unfinished(ctx.account_id)["pending"] == 1

    restarted = AGFSContextFS(client)
    restored = OutboxStore(client, restarted)
    worker = OutboxWorker(index, MockEmbedder(16), fs=restarted)
    assert worker.run_once(restored, [ctx.account_id])["succeeded"] == 1
    assert restored.get_event_status(uri, event_id) == "DONE"
    assert worker.run_once(restored, [ctx.account_id])["processed"] == 0
    assert restored.count_unfinished(ctx.account_id)["total"] == 0
    assert restarted.read_node(uri, ctx).metadata["version"] == node.metadata["version"]
    for record in build_index_records(node):
        assert index.get_record(record.id).text == record.text


def test_failed_merge_before_commit_does_not_publish_prepared_event():
    client, fs, store = make_runtime()
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    uri = api.write_memory(memory("receiver", content="Original."), ctx)["target_uri"]
    first, = store.list_pending(ctx.account_id)

    def fail_content(path, data):
        if path.endswith("/content.md"):
            raise OSError("payload unavailable")

    client.before_write = fail_content
    with pytest.raises(OSError, match="payload unavailable"):
        api.write_memory(memory("receiver", content="Replacement."), ctx)
    assert fs.read_node(uri, ctx).content == "Original."
    assert store.list_pending(ctx.account_id) == [first]
    assert not any("/.prepare-" in path for path in client.files)


@pytest.mark.parametrize("cancel", [False, True])
def test_request_scoped_recovery_respects_cancellation(cancel):
    client, fs, store = make_runtime()
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    store.register_once = Mock(side_effect=OSError("registration unavailable"))
    result = api.write_memory(memory("receiver"), ctx)
    references = result["merged_fields"]["outbox_events"]
    (uri, event_id), = references
    restored = OutboxStore(client, fs)
    if cancel:
        assert restored.cancel_pending_upserts(uri) == [event_id]
    events = restored.list_pending_events([(uri, event_id)])
    assert [event.event_id for _, event in events] == ([] if cancel else [event_id])
    assert restored.list_pending(ctx.account_id) == events


def test_lost_registration_response_does_not_replay_completed_event():
    client, fs, store = make_runtime()
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    register = store.register_once

    def lost_response(event, request):
        register(event, request)
        raise OSError("response lost")

    store.register_once = lost_response
    result = api.write_memory(memory("receiver"), ctx)
    (uri, event_id), = result["merged_fields"]["outbox_events"]
    assert store.count_unfinished(ctx.account_id)["total"] == 1
    restored = OutboxStore(client, fs)
    worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=fs)
    pending = restored.list_pending_events([(uri, event_id)])
    assert worker.run_once(restored, [ctx.account_id], pending_events=pending)["succeeded"] == 1
    assert restored.get_event_status(uri, event_id) == "DONE"
    assert restored.list_pending(ctx.account_id) == []
    assert not any("/.prepare-" in path for path in client.files)


def test_preparation_failure_leaves_no_committed_memory_or_event():
    client, fs, store = make_runtime()
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)

    def fail_prepare(path, data):
        if "/.outbox/.prepare-" in path:
            raise OSError("cannot prepare")

    client.before_write = fail_prepare
    with pytest.raises(OSError, match="cannot prepare"):
        api.write_memory(memory("receiver"), ctx)
    assert not any(path.endswith(("/content.md", "/.meta.json")) for path in client.files)
    assert store.count_unfinished(ctx.account_id)["total"] == 0
    assert store.list_pending(ctx.account_id) == []


def test_newer_committed_version_supersedes_unregistered_projection():
    client, fs, store = make_runtime()
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    store.register_once = Mock(side_effect=OSError("registration unavailable"))
    first = api.write_memory(memory("receiver", content="Original."), ctx)
    second = api.write_memory(memory("receiver", content="Replacement."), ctx)
    assert first["target_uri"] == second["target_uri"]
    restored = OutboxStore(client, fs)
    assert restored.count_unfinished(ctx.account_id)["pending"] == 1
    assert [[uri, event.event_id] for uri, event in restored.list_pending(ctx.account_id)] == (
        second["merged_fields"]["outbox_events"]
    )
    assert not any("/.prepare-" in path for path in client.files)
