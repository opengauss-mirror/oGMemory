"""Canonical session state reuses committed static files under its lease."""

from commit.outbox_scope import capture_outbox_events

import json

import pytest
from pyagfs.exceptions import AGFSClientError

from core.models import RequestContext
from core.write_contract import OUTCOMES_KEY, projection_outcome
from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
from service.api import MemoryWriteAPI
from service.extraction_checkpoint import ExtractionBatchJournal, stage_digest
from session.session_manager import SessionManager
from session.session_state import SessionState
from tests.unit.fs.test_agfs_context_fs import _AtomicMemoryAGFSClient
from tests.unit.server.test_extraction_batch_recovery import candidate


def state_stack():
    client = _AtomicMemoryAGFSClient()
    client.api_base = "memory://session-state"
    fs = AGFSContextFS(client)
    ctx = RequestContext("narrow-state", "reader", "agent", "session", "trace")
    manager = SessionManager(get_context_fs=lambda: fs)
    buffer = manager.get_or_create(ctx.session_id, ctx)
    buffer.add("user", "I repaired the receiver.", message_id="message-one")
    uri = SessionState.state_uri(ctx.account_id, ctx.session_id)
    return client, fs, ctx, manager, buffer, uri


def published(operations):
    return [entry[2].rsplit("/", 1)[-1] for entry in operations
            if entry[0] == "mv" and "/.publish-" in entry[1]]


@pytest.mark.parametrize("publication", [".overview.md", ".meta.json"])
@capture_outbox_events
def test_original_layout_restored_after_interrupted_static_update(monkeypatch, publication):
    client, fs, ctx, manager, buffer, uri = state_stack()
    assert manager.save_session_state(ctx.session_id, ctx)
    original = fs.read_node(uri, ctx)
    changed = fs.read_node(uri, ctx)
    changed.abstract = "Updated task summary"
    changed.overview = "Updated task overview"
    move = client.mv
    path = fs._uri_to_agfs_path(uri)

    def interrupt_publication(source, destination, *args, **kwargs):
        if (destination == path + publication
                and fs._read_file(path + fs.FILE_ABSTRACT) == changed.abstract):
            raise OSError("metadata publication interrupted")
        return move(source, destination, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(client, "mv", interrupt_publication)
        with fs.session_recovery_lock(uri, ctx):
            with pytest.raises(OSError, match="metadata publication interrupted"):
                fs.write_node(changed, ctx)
    recovered_fs = AGFSContextFS(client)
    recovered_manager = SessionManager(get_context_fs=lambda: recovered_fs)
    recovered_manager.get_or_create(ctx.session_id, ctx)
    assert recovered_manager.load_session_state(ctx.session_id, ctx)
    with recovered_fs.session_recovery_lock(uri, ctx):
        assert recovered_manager.save_session_state(ctx.session_id, ctx)
    restored = recovered_fs.read_node(uri, ctx)
    assert (restored.abstract, restored.overview) == (original.abstract, original.overview)
    start = len(client.operations)
    with recovered_fs.session_recovery_lock(uri, ctx):
        assert recovered_manager.save_session_state(ctx.session_id, ctx)
    assert published(client.operations[start:]) == ["content.md", ".meta.json"]


@capture_outbox_events
def test_twenty_two_saves_publish_forty_seven_state_files():
    client, fs, ctx, manager, buffer, uri = state_stack()
    saves = []
    with fs.session_recovery_lock(uri, ctx):
        for index in range(22):
            start = len(client.operations)
            buffer.extraction_summary = f"saved revision {index}"
            assert manager.save_session_state(ctx.session_id, ctx)
            saves.append(published(client.operations[start:]))
    assert saves[0] == ["content.md", ".relations.json", ".abstract.md", ".overview.md", ".meta.json"]
    assert saves[1:] == [["content.md", ".meta.json"]] * 21
    assert sum(map(len, saves)) == 47
    assert len([entry for entry in client.operations if entry[0] == "write"]) == 49
    state = fs.read_node(uri, ctx)
    assert state.metadata["session_state_layout"]["version"] == 1
    assert len(state.metadata["session_state_layout"]["sha256"]) == 64
    restored = SessionManager(get_context_fs=lambda: fs)
    restored.get_or_create(ctx.session_id, ctx)
    assert restored.load_session_state(ctx.session_id, ctx)
    assert restored.get_or_create(ctx.session_id).extraction_summary == "saved revision 21"
    assert json.loads(state.content)["buffer_messages"][0]["id"] == "message-one"


@capture_outbox_events
def test_legacy_layout_initializes_then_reuses_static_files_after_reload():
    client, fs, ctx, manager, buffer, uri = state_stack()
    assert manager.save_session_state(ctx.session_id, ctx)
    node = fs.read_node(uri, ctx)
    legacy_meta = fs._build_node_metadata(node, None)
    fs._write_file(fs._uri_to_agfs_path(uri) + fs.FILE_META, json.dumps(legacy_meta))
    with fs.session_recovery_lock(uri, ctx):
        start = len(client.operations)
        assert manager.save_session_state(ctx.session_id, ctx)
        assert published(client.operations[start:]) == ["content.md", ".relations.json", ".abstract.md", ".overview.md", ".meta.json"]
    next_fs = AGFSContextFS(client)
    next_manager = SessionManager(get_context_fs=lambda: next_fs)
    next_manager.get_or_create(ctx.session_id, ctx)
    assert next_manager.load_session_state(ctx.session_id, ctx)
    with next_fs.session_recovery_lock(uri, ctx):
        start = len(client.operations)
        assert next_manager.save_session_state(ctx.session_id, ctx)
        assert published(client.operations[start:]) == ["content.md", ".meta.json"]
    assert next_fs.read_node(uri, ctx).abstract == node.abstract
    assert next_fs.read_node(uri, ctx).overview == node.overview


@capture_outbox_events
def test_updated_static_layout_is_published_then_reused():
    client, fs, ctx, manager, buffer, uri = state_stack()
    with fs.session_recovery_lock(uri, ctx):
        assert manager.save_session_state(ctx.session_id, ctx)
        node = fs.read_node(uri, ctx)
        node.abstract = "Session tasks and extraction progress"
        node.overview = "Current session tasks, commitments and extraction progress."
        start = len(client.operations)
        fs.write_node(node, ctx)
        assert published(client.operations[start:]) == ["content.md", ".meta.json", ".relations.json", ".abstract.md", ".overview.md", ".meta.json"]
        start = len(client.operations)
        fs.write_node(node, ctx)
        assert published(client.operations[start:]) == ["content.md", ".meta.json"]
    stored = fs.read_node(uri, ctx)
    assert (stored.abstract, stored.overview) == (node.abstract, node.overview)


@capture_outbox_events
def test_saved_candidates_replay_and_finish_through_canonical_state():
    client, fs, ctx, manager, buffer, uri = state_stack()
    source = list(buffer.messages)
    messages = [{"role": "user", "content": source[0].content}]
    with fs.session_recovery_lock(uri, ctx):
        journal = ExtractionBatchJournal(manager, buffer, ctx, source, archive_id="replay-archive",
                                         messages=messages, session_time=None, session_summary="", tool_stats_text="",
                                         client_request_id="request-one")
        checkpoint = journal.checkpoint("chunk:0")
        accepted = checkpoint.accept([candidate()], 1, 0)
        writer = MemoryWriteAPI(fs, None, directory_summary_enabled=False)
        plans = writer._write_checkpointed_candidates(accepted, ctx, checkpoint)
        assert len(plans) == 1
    restored = SessionManager(get_context_fs=lambda: fs)
    restored.get_or_create(ctx.session_id, ctx)
    with fs.session_recovery_lock(uri, ctx):
        restored.enable_extraction_recovery(ctx.session_id, ctx, fs)
        next_buffer = restored.get_or_create(ctx.session_id, ctx)
        resumed = ExtractionBatchJournal.resume(restored, next_buffer, ctx)
        pending = resumed.checkpoint("chunk:0")
        replay = writer._write_checkpointed_candidates(pending.load()[0], ctx, pending)
        assert replay[0].target_uri == plans[0].target_uri
        assert fs.read_node(plans[0].target_uri, ctx).metadata["version"] == 1
        resumed.finish(outcome={"semantic_status": "COMPLETE"},
                       resolve_outcome=lambda receipt: projection_outcome(receipt, None))
    final = SessionManager(get_context_fs=lambda: fs)
    final.get_or_create(ctx.session_id, ctx)
    assert final.load_session_state(ctx.session_id, ctx)
    completed = final.get_or_create(ctx.session_id)
    assert completed.request_completed("request-one")
    assert completed.messages == []
    assert set(completed.runtime_extensions) == {OUTCOMES_KEY}
    outcomes = completed.runtime_extensions[OUTCOMES_KEY]
    assert outcomes["version"] == 1
    assert set(outcomes["entries"]) == {"request-one"}
    receipt = outcomes["entries"]["request-one"]
    assert receipt["request_id"] == "request-one"
    assert receipt["archive_id"] == "replay-archive"
    assert receipt["source_message_ids"] == receipt["archived_source_ids"] == ["message-one"]
    assert receipt["source_sha256"] == stage_digest(messages)
    assert receipt["archive_receipts"] == {"replay-archive": stage_digest(messages)}
    assert (receipt["source_status"], receipt["semantic_status"], receipt["projection_status"],
            receipt["request_status"]) == ("ARCHIVED", "COMPLETE", "NOT_REQUIRED", "SUCCEEDED")
    assert receipt["outbox_events"] == []
    assert receipt["outbox_tracking_complete"] is True
    assert fs.read_node(uri, ctx).metadata["session_state_layout"]["version"] == 1


@pytest.mark.parametrize("status", [403, 500])
def test_session_state_does_not_treat_metadata_read_errors_as_absence(monkeypatch, status):
    client, fs, ctx, manager, _, uri = state_stack()
    assert manager.save_session_state(ctx.session_id, ctx)
    node = fs.read_node(uri, ctx)
    path = fs._uri_to_agfs_path(uri) + fs.FILE_META
    original = client.read(path)

    def reject_metadata(target):
        if target == path:
            client._reject(status, "resource not found")

    with monkeypatch.context() as patch:
        patch.setattr(client, "before_read", reject_metadata)
        with pytest.raises(AGFSClientError):
            fs.write_node(node, ctx)
    assert client.read(path) == original
