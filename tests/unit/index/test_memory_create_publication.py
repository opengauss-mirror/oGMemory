"""Publication and recovery of ordinary new AGFS memories."""

import json
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest
from pyagfs.exceptions import AGFSClientError

from commit.outbox_scope import capture_outbox_events, current_outbox_events
from commit.outbox_store import OutboxStore
from commit.write_receipts import WriteOutcomeUnknownError
from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
from index.activation_projection import ACTIVATION_LEVEL, ACTIVATION_VERSION
from index.index_record_builder import build_index_records
from index.outbox_worker import OutboxWorker
from providers.embedder.mock_embedder import MockEmbedder
from providers.vector_index.in_memory_index import InMemoryVectorIndex
from service.api import MemoryWriteAPI
from tests.unit.commit.test_memory_identity import memory
from tests.unit.commit.test_request_outbox_events import make_runtime, memory_node, request_context
from tests.unit.server.test_extraction_batch_recovery import NoModel


@capture_outbox_events
def test_create_publishes_one_durable_event_without_a_second_registration():
    client, fs, store = make_runtime()
    ctx = request_context()
    store.persist_event = Mock(side_effect=OSError("registration unavailable"))
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    result = api.write_memory(memory("receiver", content="Delivered."), ctx)
    store.persist_event.assert_not_called()
    (uri, event_id), = current_outbox_events()
    assert uri == result["target_uri"]
    restarted = AGFSContextFS(client)
    restored = OutboxStore(client, restarted)
    node = restarted.read_node(uri, ctx)
    assert node.metadata["version"] == 1
    assert restored.count_unfinished(ctx.account_id)["pending"] == 1
    pending = restored.list_pending_events([(uri, event_id)])
    assert pending == restored.list_pending(ctx.account_id)
    index = InMemoryVectorIndex(16)
    worker = OutboxWorker(index, MockEmbedder(16), fs=restarted)
    assert worker.run_once(restored, [ctx.account_id], pending_events=pending)["succeeded"] == 1
    assert restored.get_event_status(uri, event_id) == "DONE"
    assert worker.run_once(restored, [ctx.account_id])["processed"] == 0
    for record in build_index_records(node):
        assert index.get_record(record.id).text == record.text


def test_create_rejects_event_for_different_content_before_publication():
    client, fs, _ = make_runtime()
    ctx = request_context()
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    node = replace(memory_node(ctx), metadata={"_expected_version": 0})
    event = store.build_write_event(replace(node, content="Earlier content."))
    with pytest.raises(ValueError, match="records do not match"):
        store.publish_memory_create(node, ctx, event, fs.create_memory_with_outbox)
    assert not any(path.startswith(fs._uri_to_agfs_path(node.uri)) for path in client.files)
    assert not store._lexical_queue_entries(ctx.account_id)


@pytest.mark.parametrize("recreated", [None, "different_time", "same_time"])
def test_interrupted_create_with_empty_records_is_not_republished_on_restart(recreated):
    client, fs, _ = make_runtime()
    ctx = request_context()
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    node = replace(memory_node(ctx), metadata={
        "_expected_version": 0, "indexing_disabled": True, "created_at": "2021-01-01T00:00:00Z",
    })
    event = store.build_write_event(node)
    assert event.payload["records"] == []

    def interrupt(source, target):
        if ".create-" in source.rsplit("/", 1)[-1]:
            raise OSError("create unpublished")

    with patch.object(client, "before_mv", interrupt), pytest.raises(OSError, match="create unpublished"):
        store.publish_memory_create(node, ctx, event, fs.create_memory_with_outbox)
    raw = client.read(f"{store._lexical_queue(ctx.account_id)}/{event.event_id}.json")
    if recreated == "same_time":
        replacement = store.build_write_event(node)
        store.publish_memory_create(node, ctx, replacement, fs.create_memory_with_outbox)
    elif recreated:
        fs.write_node(replace(node, metadata={**node.metadata, "created_at": "2020-01-01T00:00:00Z"}), ctx)
    restored = OutboxStore(client, AGFSContextFS(client), invalidate_lexical_scopes=Mock())
    if recreated == "same_time":
        for _ in range(2):
            restored.list_pending(ctx.account_id)
            assert restored.get_event_status(node.uri, replacement.event_id) == "PENDING"
            assert restored._lexical_queue_entries(ctx.account_id) == {replacement.event_id + ".json"}
    else:
        assert restored.list_pending(ctx.account_id) == []
        assert not restored._lexical_queue_entries(ctx.account_id)
    assert restored.get_event_status(node.uri, event.event_id) is None
    assert json.loads(raw)["payload"]["staged_memory_create"] is True


def test_recover_create_by_original_event_id_after_versioned_merge():
    client, fs, _ = make_runtime()
    ctx = request_context()
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    node = replace(memory_node(ctx), metadata={"_expected_version": 0})
    event = store.build_write_event(node)
    store.publish_memory_create(node, ctx, event, fs.create_memory_with_outbox)
    path = fs._uri_to_agfs_path(node.uri)
    client.rm(path + f".outbox/{event.event_id}.json")
    fs.write_node(replace(node, content="Updated.", metadata={"_expected_version": 1}), ctx)
    assert json.loads(client.read(path + ".meta.json"))["_memory_create_event_id"] == event.event_id
    restored = OutboxStore(client, AGFSContextFS(client), invalidate_lexical_scopes=Mock())
    restored.list_pending(ctx.account_id)
    assert restored.get_event_status(node.uri, event.event_id) == "PENDING"


@pytest.mark.parametrize("dreaming", [False, True])
def test_in_place_memory_rewrite_keeps_original_create_recoverable(dreaming):
    client, fs, _ = make_runtime()
    fs.dreaming_enabled = dreaming
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    uri = api.write_memory(memory("receiver"), ctx)["target_uri"]
    ((_, event),) = store.list_pending(ctx.account_id)
    path = fs._uri_to_agfs_path(uri)
    node = fs.read_node(uri, ctx)
    assert "_memory_create_event_id" not in node.metadata
    fs.write_node(node, ctx)
    assert json.loads(client.read(path + ".meta.json"))["_memory_create_event_id"] == event.event_id
    client.rm(path + f".outbox/{event.event_id}.json")
    restarted = AGFSContextFS(client, dreaming_enabled=dreaming)
    restored = OutboxStore(client, restarted, invalidate_lexical_scopes=Mock())
    restored.list_pending(ctx.account_id)
    assert restored.get_event_status(uri, event.event_id) == "PENDING"
    worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=restarted)
    assert worker.run_once(restored, [ctx.account_id])["succeeded"] == 1
    assert worker.run_once(restored, [ctx.account_id])["processed"] == 0


def test_unpublished_create_is_invisible_to_pollers():
    client, fs, store = make_runtime()
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)

    def interrupted(source, target):
        if ".create-" in source.rsplit("/", 1)[-1]:
            assert store.count_unfinished(ctx.account_id)["total"] == 0
            assert store.list_pending(ctx.account_id) == []
            raise OSError("create unpublished")

    client.before_mv = interrupted
    with pytest.raises(OSError, match="create unpublished"):
        api.write_memory(memory("receiver"), ctx)
    assert store.list_pending(ctx.account_id) == []
    assert not any(".create-" in path for path in client.directories)


@pytest.mark.parametrize("unavailable", [False, True])
def test_live_create_blocks_certified_lexical_readiness(unavailable):
    client, fs, _ = make_runtime()
    ctx = request_context()
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    observer = OutboxStore(client, AGFSContextFS(client), invalidate_lexical_scopes=Mock())
    assert observer.prepare_lexical_projection(account_id=ctx.account_id)
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    if unavailable:
        publish = store._publish_event_file
        store._publish_event_file = Mock(side_effect=OSError("lexical unavailable"))
        with pytest.raises(OSError, match="lexical unavailable"):
            api.write_memory(memory("receiver"), ctx)
        assert observer.list_pending(ctx.account_id) == []
        assert observer.projection_is_quiescent(account_id=ctx.account_id) is True
        assert not any(path.endswith("/content.md") for path in client.files)
        store._publish_event_file = publish
    result = api.write_memory(memory("receiver"), ctx)
    assert fs.read_node(result["target_uri"], ctx).metadata["version"] == 1
    assert observer.count_unfinished(ctx.account_id)["pending"] == 1
    assert observer.projection_is_quiescent(account_id=ctx.account_id) is False

    worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=fs)
    assert worker.run_once(observer, [ctx.account_id])["succeeded"] == 1
    assert worker.run_once(observer, [ctx.account_id])["processed"] == 0
    assert observer.projection_is_quiescent(account_id=ctx.account_id) is True


@pytest.mark.parametrize("activation", [False, True])
@pytest.mark.parametrize("dreaming", [False, True])
@capture_outbox_events
def test_lost_create_response_confirms_node_and_event_without_repeating_write(dreaming, activation):
    client, fs, _ = make_runtime()
    fs.dreaming_enabled = dreaming
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)

    build = store.build_write_event
    built = []

    def build_with_logical_creation_time(node):
        node.metadata["created_at"] = "2020-01-01T00:00:00+00:00"
        event = build(node)
        built.append((event, deepcopy(event.payload)))
        return event

    store.build_write_event = build_with_logical_creation_time

    def lost_response(source, target):
        if ".create-" in source.rsplit("/", 1)[-1]:
            raise OSError("response lost")

    client.after_mv = lost_response
    metadata = {"update_activation": "Inspect receiver", "update_activation_version": ACTIVATION_VERSION}
    uri = api.write_memory(memory("receiver", metadata=metadata if activation else {}), ctx)["target_uri"]
    assert fs.read_node(uri, ctx).metadata["version"] == 1
    assert store.count_unfinished(ctx.account_id)["total"] == 1
    (target, event_id), = current_outbox_events()
    assert target == uri
    (original, initial_payload), = built
    assert original.event_id == event_id
    assert original.payload == initial_payload
    node = fs.read_node(uri, ctx)
    if dreaming:
        assert node.metadata["_storage_created_at"] != node.metadata["created_at"]
    (_, event), = store.list_pending_events([(uri, event_id)])
    assert any(record["level"] == ACTIVATION_LEVEL for record in event.payload["records"]) == activation
    assert fs._canonical_index_records(event.payload["records"]) == fs._canonical_node_index_records(node)
    queue = store._lexical_queue(ctx.account_id)
    assert client.read(f"{queue}/{event_id}.json") == client.read(fs._uri_to_agfs_path(uri) + f".outbox/{event_id}.json")
    restarted = AGFSContextFS(client, dreaming_enabled=dreaming)
    restored = OutboxStore(client, restarted, invalidate_lexical_scopes=Mock())
    worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=restarted)
    assert worker.run_once(restored, [ctx.account_id])["succeeded"] == 1
    assert worker.run_once(restored, [ctx.account_id])["processed"] == 0
    assert restored.get_event_status(uri, event_id) == "DONE"


@pytest.mark.parametrize("timestamp_marker", [False, True])
@pytest.mark.parametrize("status", [403, 500])
def test_recovery_keeps_lexical_copy_until_metadata_is_readable(status, timestamp_marker):
    client, fs, _ = make_runtime()
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    ctx = request_context()
    assert store.prepare_lexical_projection(account_id=ctx.account_id)
    node = memory_node(ctx)
    fs.write_node(node, ctx)
    committed = fs.read_node(node.uri, ctx)
    event = store.build_write_event(committed)
    if timestamp_marker:
        event.payload["staged_memory_created_at"] = committed.metadata["created_at"]
    path = fs._uri_to_agfs_path(node.uri)

    # A previous writer persisted the lexical entry but could not register the node event.
    def interrupt(source, target):
        if target.startswith(path + ".outbox/"):
            raise OSError("registration interrupted")

    with patch.object(client, "before_mv", interrupt), pytest.raises(OSError, match="registration interrupted"):
        store.persist_event(event)

    def unreadable(target):
        if target == path + ".meta.json":
            client._reject(status, "resource not found")

    with patch.object(client, "before_read", unreadable):
        assert store.list_pending(ctx.account_id) == []
        assert store.projection_is_quiescent(account_id=ctx.account_id) is False
    assert store._lexical_queue_entries(ctx.account_id) == {event.event_id + ".json"}
    worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=fs)
    store.list_pending(ctx.account_id)
    assert store.get_event_status(node.uri, event.event_id) == "PENDING"
    assert worker.run_once(store, [ctx.account_id])["succeeded"] == 1
    assert worker.run_once(store, [ctx.account_id])["processed"] == 0
    assert store.projection_is_quiescent(account_id=ctx.account_id) is True


@pytest.mark.parametrize("status", [403, 500])
def test_lost_create_response_with_unreadable_publication_is_unconfirmed(status):
    client, fs, store = make_runtime()
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)

    def lost_response(source, target):
        if ".create-" in source.rsplit("/", 1)[-1]:
            def unreadable(path):
                if path == target + "/.meta.json" or path.startswith(target + "/.outbox/"):
                    client._reject(status, "resource not found")

            client.before_read = unreadable
            raise OSError("response lost")

    client.after_mv = lost_response
    with pytest.raises(WriteOutcomeUnknownError):
        api.write_memory(memory("receiver"), ctx)
    client.before_read = None
    ((uri, event),) = store.list_pending(ctx.account_id)
    assert fs.read_node(uri, ctx).metadata["version"] == 1
    assert store.get_event_status(uri, event.event_id) == "PENDING"


@pytest.mark.parametrize("status", [403, 500])
def test_lexical_queue_listing_failure_cannot_certify_readiness(status):
    client, fs, _ = make_runtime()
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    ctx = request_context()
    assert store.prepare_lexical_projection(account_id=ctx.account_id)

    def unavailable(path):
        client._reject(status, "resource not found")

    assert store.projection_is_quiescent(account_id=ctx.account_id) is True
    with patch.object(client, "ls", unavailable), pytest.raises(AGFSClientError):
        store.projection_is_quiescent(account_id=ctx.account_id)


@pytest.mark.parametrize("failure", [403, 500, "json", "utf8"])
def test_in_place_rewrite_cannot_discard_unreadable_creation_metadata(failure):
    client, fs, store = make_runtime()
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    uri = api.write_memory(memory("receiver"), ctx)["target_uri"]
    node = fs.read_node(uri, ctx)
    path = fs._uri_to_agfs_path(uri) + ".meta.json"
    read = client.read
    original = read(path)

    def unreadable(target):
        if target != path:
            return read(target)
        if isinstance(failure, int):
            client._reject(failure, "resource not found")
        return b"{" if failure == "json" else b"\xff"

    error = {"json": json.JSONDecodeError, "utf8": UnicodeDecodeError}.get(failure, AGFSClientError)
    with patch.object(client, "read", unreadable), pytest.raises(error):
        fs.write_node(replace(node, content="Uncommitted."), ctx)
    assert read(path) == original
    assert fs.read_node(uri, ctx).content == node.content
