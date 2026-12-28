"""AGFS publication failures at the ordinary memory API boundary."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from commit.outbox_scope import capture_outbox_events, current_outbox_events
from commit.outbox_store import OutboxStore, prepared_memory_name
from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
from index.index_record_builder import build_index_records
from index.outbox_worker import OutboxWorker
from providers.embedder.mock_embedder import MockEmbedder
from providers.lexical_backfill import LexicalBackfill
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
    old, current = (call.args[0] for call in store.register_once.call_args_list)
    assert fs.memory_projection_state(old) == "uncommitted"
    assert fs.memory_projection_state(current) == "committed"
    restored = OutboxStore(client, fs)
    assert restored.count_unfinished(ctx.account_id)["pending"] == 1
    assert [[uri, event.event_id] for uri, event in restored.list_pending(ctx.account_id)] == (
        second["merged_fields"]["outbox_events"]
    )
    assert not any("/.prepare-" in path for path in client.files)


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("switch_config", [False, True])
def test_committed_preparation_blocks_certified_lexical_readiness(cancel, switch_config):
    client, fs, _ = make_runtime()
    ctx = request_context()
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    observer = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    assert observer.prepare_lexical_projection(account_id=ctx.account_id)
    assert observer.projection_is_quiescent(account_id=ctx.account_id) is True
    lexical = Mock()
    scopes = [ctx.user_space_name()]
    lexical.ready_scopes.return_value = frozenset(scopes)
    backfill = LexicalBackfill(observer, lexical)
    assert backfill.ensure_ready(ctx, scopes)
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    store.register_once = Mock(side_effect=OSError("registration unavailable"))
    result = api.write_memory(memory("receiver"), ctx)
    (uri, event_id), = result["merged_fields"]["outbox_events"]
    marker = f"{store._lexical_queue(ctx.account_id)}/{prepared_memory_name(event_id)}"
    reference = {"uri": uri, "event_id": event_id, "event_type": "UPSERT_CONTEXT"}
    assert client.read(marker) == json.dumps(reference).encode()
    assert observer.projection_is_quiescent(account_id=ctx.account_id) is False
    assert not backfill.ensure_ready(ctx, scopes)
    assert observer.count_unfinished(ctx.account_id)["total"] == 1
    recovery = OutboxStore(client, AGFSContextFS(client)) if switch_config else observer
    if cancel:
        assert recovery.cancel_pending_upserts(uri) == [event_id]
    else:
        pending = recovery.list_pending_events([(uri, event_id)])
        assert observer.projection_is_quiescent(account_id=ctx.account_id) is False
        worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=fs)
        assert worker.run_once(observer, [ctx.account_id], pending_events=pending)["succeeded"] == 1
        assert observer.get_event_status(uri, event_id) == "DONE"
    assert observer.projection_is_quiescent(account_id=ctx.account_id) is True
    assert backfill.ensure_ready(ctx, scopes)
    assert observer.list_pending(ctx.account_id) == []
    assert observer.count_unfinished(ctx.account_id)["total"] == 0


@pytest.fixture
def partial_lexical_publication(monkeypatch):
    client, fs, _ = make_runtime()
    ctx = request_context()
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    assert store.prepare_lexical_projection(account_id=ctx.account_id)
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    publish = store._publish_event_file

    def fail_node_event(directory, event_id, raw, *, node_uri):
        if directory.endswith("/.outbox"):
            raise OSError("node event unavailable")
        publish(directory, event_id, raw, node_uri=node_uri)

    with monkeypatch.context() as fault:
        fault.setattr(store, "_publish_event_file", fail_node_event)
        first = api.write_memory(memory("receiver", content="Delivered."), ctx)
    (uri, old_id), = first["merged_fields"]["outbox_events"]
    assert old_id + ".json" in store._lexical_queue_entries(ctx.account_id)
    assert store.get_event_status(uri, old_id) is None
    return SimpleNamespace(client=client, fs=fs, ctx=ctx, store=store, api=api, uri=uri, event_id=old_id)


@pytest.mark.parametrize("switch_config", [False, True])
def test_partial_lexical_publication_does_not_revive_superseded_version(partial_lexical_publication, switch_config):
    case = partial_lexical_publication
    ctx = case.ctx
    second = case.api.write_memory(memory("receiver", content="Repaired."), ctx)
    assert second["target_uri"] == case.uri
    node = case.fs.read_node(case.uri, ctx)
    assert node.metadata["version"] == 2
    if switch_config:
        disabled = OutboxStore(case.client, AGFSContextFS(case.client))
        assert len(disabled.list_pending(ctx.account_id)) == 1
        assert case.store._lexical_queue_entries(ctx.account_id) == {node.metadata["_projection_event_id"] + ".json"}
    restored = OutboxStore(case.client, case.fs, invalidate_lexical_scopes=Mock())
    for _ in range(2):
        pending = restored.list_pending(ctx.account_id)
        assert [event.event_id for _, event in pending] == [node.metadata["_projection_event_id"]]
        assert restored.get_event_status(case.uri, case.event_id) is None
        assert restored.count_unfinished(ctx.account_id)["total"] == 1
    index = InMemoryVectorIndex(16)
    worker = OutboxWorker(index, MockEmbedder(16), fs=case.fs)
    assert worker.run_once(restored, [ctx.account_id])["succeeded"] == 1
    assert worker.run_once(restored, [ctx.account_id])["processed"] == 0
    assert case.store.projection_is_quiescent(account_id=ctx.account_id) is True
    for record in build_index_records(node):
        assert index.get_record(record.id).text == record.text


def test_lexical_preparation_without_node_commit_is_retired_by_polling():
    client, fs, _ = make_runtime()
    ctx = request_context()
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    assert store.prepare_lexical_projection(account_id=ctx.account_id)
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)

    def fail_payload(path, data):
        if path.endswith("/content.md"):
            raise OSError("write interrupted")

    client.before_write = fail_payload
    with pytest.raises(OSError, match="write interrupted"):
        api.write_memory(memory("receiver"), ctx)
    assert store.list_pending(ctx.account_id) == []
    assert store.count_unfinished(ctx.account_id)["total"] == 0
    assert store.projection_is_quiescent(account_id=ctx.account_id) is True


def test_cancellation_waits_for_recovery_before_listing_and_releases_lease():
    client, fs, _ = make_runtime()
    ctx = request_context()
    writer = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    assert writer.prepare_lexical_projection(account_id=ctx.account_id)
    writer.register_once = Mock(side_effect=OSError("registration unavailable"))
    api = MemoryWriteAPI(fs, NoModel(), writer, directory_summary_enabled=False)
    result = api.write_memory(memory("receiver"), ctx)
    (uri, event_id), = result["merged_fields"]["outbox_events"]
    references = [(uri, event_id)]
    other = OutboxStore(client, AGFSContextFS(client), invalidate_lexical_scopes=Mock())
    waiting = Event()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with writer.processing_lock(uri) as lease:
            with other.processing_lock(uri) as nested:
                assert nested is lease
                assert nested.outbox_directory in client.directories
                with pytest.raises(AttributeError):
                    nested.outbox_directory = "other"

            def observe_lock(source, target):
                if target == lease.lock_path:
                    waiting.set()

            client.before_mv = observe_lock
            client.list_paths.clear()
            cancelled = pool.submit(other.cancel_pending_upserts, uri)
            assert waiting.wait(3)
            assert not cancelled.done()
            assert writer._uri_to_agfs_path(uri) + ".outbox/" not in client.list_paths
            pending = writer.list_pending_events(references)
            assert [(item_uri, event.event_id) for item_uri, event in pending] == references
            lease.ensure_owned()
        assert cancelled.result(timeout=5) == [event_id]

    assert other.cancel_pending_upserts(uri) == []
    assert writer.list_pending_events(references) == []
    assert writer.list_pending(ctx.account_id) == []
    assert writer.count_unfinished(ctx.account_id)["total"] == 0
    assert writer.projection_is_quiescent(account_id=ctx.account_id) is True
    assert not any(".outbox-processing-" in path for path in client.directories)
    with writer.claim_processing_event(pending[0][1], uri, "worker") as acquired:
        assert not acquired


def test_cancel_after_lexical_configuration_change_retries_cleanup(partial_lexical_publication, monkeypatch):
    case = partial_lexical_publication
    ctx = case.ctx
    uri = case.uri
    event_id = case.event_id
    disabled = OutboxStore(case.client, AGFSContextFS(case.client))
    old_entry = f"{case.store._lexical_queue(ctx.account_id)}/{event_id}.json"
    remove = case.client.rm

    def unavailable(path, **kwargs):
        if path == old_entry:
            raise OSError("queue cleanup unavailable")
        return remove(path, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(case.client, "rm", unavailable)
        with pytest.raises(OSError, match="queue cleanup unavailable"):
            disabled.cancel_pending_upserts(uri)
    assert disabled.count_unfinished(ctx.account_id)["total"] == 1
    assert disabled.cancel_pending_upserts(uri) == [event_id]
    assert disabled.cancel_pending_upserts(uri) == []
    assert case.store.projection_is_quiescent(account_id=ctx.account_id) is True
    restored = OutboxStore(case.client, AGFSContextFS(case.client), invalidate_lexical_scopes=Mock())
    for _ in range(2):
        assert restored.list_pending(ctx.account_id) == []
        assert restored.list_pending_events([(uri, event_id)]) == []
    assert restored.count_unfinished(ctx.account_id)["total"] == 0
    assert not any(".outbox-processing-" in path for path in case.client.directories)


def test_lexical_configuration_change_preserves_committed_event(partial_lexical_publication):
    case = partial_lexical_publication
    ctx = case.ctx
    uri = case.uri
    event_id = case.event_id
    disabled = OutboxStore(case.client, AGFSContextFS(case.client))
    references = [(uri, event_id)]
    assert [(u, e.event_id) for u, e in disabled.list_pending_events(references)] == references
    assert case.store._lexical_queue_entries(ctx.account_id) == {event_id + ".json"}
    fs = AGFSContextFS(case.client)
    restored = OutboxStore(case.client, fs, invalidate_lexical_scopes=Mock())
    worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=fs)
    assert worker.run_once(restored, [ctx.account_id])["succeeded"] == 1
    assert restored.get_event_status(uri, event_id) == "DONE"
    assert case.store.projection_is_quiescent(account_id=ctx.account_id) is True
    assert worker.run_once(restored, [ctx.account_id])["processed"] == 0


@pytest.mark.parametrize("retry_cancel", [True, False])
@pytest.mark.parametrize("lost_response", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_interrupted_cancellation_keeps_live_work_tracked(monkeypatch, retry_cancel, lost_response, legacy):
    client, fs, _ = make_runtime()
    ctx = request_context()
    observer = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    assert observer.prepare_lexical_projection(account_id=ctx.account_id)
    api = MemoryWriteAPI(fs, NoModel(), observer, directory_summary_enabled=False)
    if lost_response:
        register = observer.register_once

        def lose_response(event, request):
            register(event, request)
            raise OSError("registration response lost")

        monkeypatch.setattr(observer, "register_once", lose_response)
    uri = api.write_memory(memory("receiver"), ctx)["target_uri"]
    references = [(uri, fs.read_node(uri, ctx).metadata["_projection_event_id"])]
    (_, event), = observer.list_pending_events(references)
    path = observer._uri_to_agfs_path(uri) + f".outbox/{event.event_id}.json"
    queue = observer._lexical_queue(ctx.account_id)
    published = client.read(f"{queue}/{event.event_id}.json")
    remove = client.rm

    def unavailable(target, **kwargs):
        if target == path:
            raise OSError("node cleanup unavailable")
        return remove(target, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(client, "rm", unavailable)
        with pytest.raises(OSError, match="node cleanup unavailable"):
            OutboxStore(client, AGFSContextFS(client)).cancel_pending_upserts(uri)
    marker = f"{queue}/.cancel-{event.event_id}.json"
    assert client.read(marker) == published
    assert observer._lexical_queue_entries(ctx.account_id) == {f".cancel-{event.event_id}.json"}
    if legacy:
        # Previous versions moved the same complete event to the preparation path.
        client.mv(marker, f"{queue}/{prepared_memory_name(event.event_id)}")
        assert client.read(f"{queue}/{prepared_memory_name(event.event_id)}") == published
    assert observer.projection_is_quiescent(account_id=ctx.account_id) is False
    restored = OutboxStore(client, AGFSContextFS(client), invalidate_lexical_scopes=Mock())
    assert restored.count_unfinished(ctx.account_id)["total"] == 1
    assert [(u, e.event_id) for u, e in restored.list_pending(ctx.account_id)] == references
    assert client.read(f"{queue}/{event.event_id}.json") == published
    assert observer.projection_is_quiescent(account_id=ctx.account_id) is False
    if retry_cancel:
        assert restored.cancel_pending_upserts(uri) == [event.event_id]
        assert restored.cancel_pending_upserts(uri) == []
    else:
        worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=fs)
        assert worker.run_once(restored, [ctx.account_id])["succeeded"] == 1
        assert restored.get_event_status(uri, event.event_id) == "DONE"
    assert observer.projection_is_quiescent(account_id=ctx.account_id) is True
    for _ in range(2):
        assert restored.list_pending(ctx.account_id) == []
        assert restored.list_pending_events(references) == []
    assert restored.count_unfinished(ctx.account_id)["total"] == 0


def test_poll_retires_interrupted_cleanup_without_republishing(monkeypatch):
    client, fs, _ = make_runtime()
    ctx = request_context()
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    assert store.prepare_lexical_projection(account_id=ctx.account_id)
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    uri = api.write_memory(memory("receiver"), ctx)["target_uri"]
    (_, event), = store.list_pending(ctx.account_id)
    marker = f"{store._lexical_queue(ctx.account_id)}/.cancel-{event.event_id}.json"
    remove = client.rm

    def unavailable(path, **kwargs):
        if path == marker and marker in client.files:
            raise OSError("final cleanup unavailable")
        return remove(path, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(client, "rm", unavailable)
        with pytest.raises(OSError, match="final cleanup unavailable"):
            store.cancel_pending_upserts(uri)
    assert store.get_event_status(uri, event.event_id) is None
    assert store.projection_is_quiescent(account_id=ctx.account_id) is False
    restored = OutboxStore(client, AGFSContextFS(client), invalidate_lexical_scopes=Mock())
    for _ in range(2):
        assert restored.list_pending(ctx.account_id) == []
        assert restored.list_pending_events([(uri, event.event_id)]) == []
    assert store.projection_is_quiescent(account_id=ctx.account_id) is True
    assert restored.cancel_pending_upserts(uri) == []


@pytest.mark.parametrize("lexical", [False, True])
def test_recovery_publication_is_retired_with_its_lease(monkeypatch, lexical):
    from fs.agfs_adapter import agfs_context_fs

    client, fs, _ = make_runtime()
    ctx = request_context()
    invalidate = Mock() if lexical else None
    store = OutboxStore(client, fs, invalidate_lexical_scopes=invalidate)
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    store.register_once = Mock(side_effect=OSError("registration unavailable"))
    result = api.write_memory(memory("receiver"), ctx)
    (uri, event_id), = result["merged_fields"]["outbox_events"]
    references = [(uri, event_id)]
    successor = OutboxStore(client, AGFSContextFS(client), invalidate_lexical_scopes=invalidate)
    directory = store._lexical_queue(ctx.account_id) if lexical else store._uri_to_agfs_path(uri) + ".outbox"
    staged, resume = Event(), Event()
    sources = []

    def before_move(source, target):
        if target == f"{directory}/{event_id}.json":
            sources.append(source)
            staged.set()
            assert resume.wait(10)

    client.before_mv = before_move
    with ThreadPoolExecutor(max_workers=1) as pool:
        recovery = pool.submit(store.list_pending_events, references)
        try:
            assert staged.wait(5)
            with monkeypatch.context() as clock:
                clock.setattr(agfs_context_fs, "_RESOURCE_MUTATION_LOCK_STALE_AFTER", timedelta(0))
                assert successor.cancel_pending_upserts(uri) == [event_id]
            assert len(sources) == 1
            assert sources[0] not in client.files
        finally:
            resume.set()
        assert recovery.result(timeout=5) == []

    assert successor.get_event_status(uri, event_id) is None
    assert successor.cancel_pending_upserts(uri) == []
    for _ in range(2):
        assert successor.list_pending_events(references) == []
        assert successor.list_pending(ctx.account_id) == []
    assert not successor._lexical_queue_entries(ctx.account_id)
    assert successor.count_unfinished(ctx.account_id)["total"] == 0
    assert not any(".outbox-processing-" in path for path in client.directories)


@pytest.mark.parametrize("cancel", [False, True])
def test_recovery_defers_while_merge_metadata_is_staged(monkeypatch, cancel):
    from commit.write_receipts import WriteOutcomeUnknownError
    from core.errors import ConcurrentModificationError
    from fs.agfs_adapter import agfs_context_fs

    client, fs, _ = make_runtime()
    invalidate = Mock() if cancel else None
    store = OutboxStore(client, fs, invalidate_lexical_scopes=invalidate)
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    uri = api.write_memory(memory("receiver", content="Delivered."), ctx)["target_uri"]
    worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=fs)
    assert worker.run_once(store, [ctx.account_id])["succeeded"] == 1
    successor = OutboxStore(client, AGFSContextFS(client), invalidate_lexical_scopes=invalidate)
    assert successor.prepare_lexical_projection(account_id=ctx.account_id)
    staged, resume = Event(), Event()

    def before_move(source, target):
        if ".meta.update-" in source and target == fs._uri_to_agfs_path(uri) + ".meta.json":
            staged.set()
            assert resume.wait(10)

    client.before_mv = before_move
    with ThreadPoolExecutor(max_workers=1) as pool:
        write = pool.submit(api.write_memory, memory("receiver", content="Repaired."), ctx)
        try:
            assert staged.wait(5)
            with monkeypatch.context() as clock:
                clock.setattr(agfs_context_fs, "_RESOURCE_MUTATION_LOCK_STALE_AFTER", timedelta(0))
                if cancel:
                    with pytest.raises(ConcurrentModificationError):
                        successor.cancel_pending_upserts(uri)
                    assert successor.projection_is_quiescent(account_id=ctx.account_id) is False
                assert successor.list_pending(ctx.account_id) == []
                assert successor.count_unfinished(ctx.account_id)["pending"] == 1
        finally:
            resume.set()
        with pytest.raises(WriteOutcomeUnknownError):
            write.result(timeout=5)

    node = fs.read_node(uri, ctx)
    assert node.metadata["version"] == 2
    assert "Repaired." in node.content
    assert worker.run_once(successor, [ctx.account_id])["succeeded"] == 1
    assert successor.get_event_status(uri, node.metadata["_projection_event_id"]) == "DONE"
    assert worker.run_once(successor, [ctx.account_id])["processed"] == 0
    assert successor.projection_is_quiescent(account_id=ctx.account_id) is True
    assert successor.cancel_pending_upserts(uri) == []


def test_count_tracks_preparation_promoted_during_listing(monkeypatch):
    client, fs, store = make_runtime()
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    store.register_once = Mock(side_effect=OSError("registration unavailable"))
    result = api.write_memory(memory("receiver"), ctx)
    (uri, event_id), = result["merged_fields"]["outbox_events"]
    successor = OutboxStore(client, AGFSContextFS(client))
    listing = client.ls

    def promote_after_listing(path):
        entries = listing(path)
        if path == fs._uri_to_agfs_path(uri) + ".outbox/":
            assert len(successor.list_pending_events([(uri, event_id)])) == 1
        return entries

    monkeypatch.setattr(client, "ls", promote_after_listing)
    assert store.count_unfinished(ctx.account_id)["pending"] == 1
    assert successor.get_event_status(uri, event_id) == "PENDING"


@pytest.mark.parametrize("late_commit", [False, True])
def test_poll_recovers_abandoned_merge_after_update_lease_expires(monkeypatch, late_commit):
    from fs.agfs_adapter import agfs_context_fs

    client, fs, _ = make_runtime()
    ctx = request_context()
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    uri = api.write_memory(memory("receiver", content="Delivered."), ctx)["target_uri"]
    worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=fs)
    assert worker.run_once(store, [ctx.account_id])["succeeded"] == 1

    # Restart from the durable snapshot just before the metadata swap.
    disk, restarted, _ = make_runtime()
    restored = OutboxStore(disk, restarted, invalidate_lexical_scopes=Mock())
    node_path = fs._uri_to_agfs_path(uri)

    def snapshot(source, target):
        if ".meta.update-" in source and target == node_path + ".meta.json":
            disk.files = client.files.copy()
            disk.directories = client.directories.copy()

    client.before_mv = snapshot
    api.write_memory(memory("receiver", content="Repaired."), ctx)
    staged, = [path for path in disk.files if path.startswith(node_path + ".meta.update-")]
    event_id = json.loads(disk.files[staged])["_projection_event_id"]
    monkeypatch.setattr(agfs_context_fs, "_RESOURCE_MUTATION_LOCK_STALE_AFTER", timedelta(0))
    assert restored.list_pending(ctx.account_id) == []
    assert staged in disk.files
    assert not restored.prepare_lexical_projection(account_id=ctx.account_id)

    monkeypatch.setattr(agfs_context_fs, "_UPDATE_LOCK_STALE_AFTER", timedelta(0))
    event = restored._prepared_memory(node_path + ".outbox", prepared_memory_name(event_id))
    snapshot_files = disk.files.copy()
    assert restarted.memory_projection_state(event) == "unsettled"
    assert restored.count_unfinished(ctx.account_id)["pending"] == 1
    assert disk.files == snapshot_files
    assert staged in disk.files
    if late_commit:
        remove = disk.rm

        def publish_before_retirement(path, **kwargs):
            if path == staged:
                disk.mv(staged, node_path + ".meta.json")
            return remove(path, **kwargs)

        monkeypatch.setattr(disk, "rm", publish_before_retirement)

    worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=restarted)
    assert worker.run_once(restored, [ctx.account_id])["processed"] == int(late_commit)
    assert restored.get_event_status(uri, event_id) == ("DONE" if late_commit else None)
    assert worker.run_once(restored, [ctx.account_id])["processed"] == 0
    assert restored.count_unfinished(ctx.account_id)["total"] == 0
    assert staged not in disk.files
    assert restarted.read_node(uri, ctx).metadata["version"] == 1 + int(late_commit)
    assert restored.prepare_lexical_projection(account_id=ctx.account_id)
    assert restored.projection_is_quiescent(account_id=ctx.account_id)


@pytest.mark.parametrize("merge", [False, True])
def test_write_cannot_commit_after_lexical_preparation_is_retired(monkeypatch, merge):
    from commit.write_receipts import WriteOutcomeUnknownError
    from fs.agfs_adapter import agfs_context_fs

    client, fs, _ = make_runtime()
    ctx = request_context()
    writer = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    observer = OutboxStore(client, AGFSContextFS(client), invalidate_lexical_scopes=Mock())
    assert observer.prepare_lexical_projection(account_id=ctx.account_id)
    api = MemoryWriteAPI(fs, NoModel(), writer, directory_summary_enabled=False)
    if merge:
        uri = api.write_memory(memory("receiver", content="Original."), ctx)["target_uri"]
        worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=fs)
        assert worker.run_once(writer, [ctx.account_id])["succeeded"] == 1
    staged, resume = Event(), Event()
    targets = []

    def before_move(source, target):
        at_commit = "/.outbox/.prepare-" in target if merge else ".create-" in source.rsplit("/", 1)[-1]
        if at_commit:
            targets.append(target)
            staged.set()
            assert resume.wait(10)

    client.before_mv = before_move
    with ThreadPoolExecutor(max_workers=1) as pool:
        write = pool.submit(api.write_memory, memory("receiver", content="Replacement."), ctx)
        try:
            assert staged.wait(5)
            assert observer.projection_is_quiescent(account_id=ctx.account_id) is False
            with monkeypatch.context() as clock:
                clock.setattr(agfs_context_fs, "_RESOURCE_MUTATION_LOCK_STALE_AFTER", timedelta(0))
                assert observer.list_pending(ctx.account_id) == []
            assert observer.projection_is_quiescent(account_id=ctx.account_id) is True
        finally:
            resume.set()
        with pytest.raises(WriteOutcomeUnknownError):
            write.result(timeout=5)
    assert len(targets) == 1
    if merge:
        original = fs.read_node(uri, ctx)
        assert original.content == "Original."
        assert original.metadata["version"] == 1
    else:
        assert targets[0] not in client.directories
    assert observer.count_unfinished(ctx.account_id)["total"] == 0
    assert observer.list_pending(ctx.account_id) == []
