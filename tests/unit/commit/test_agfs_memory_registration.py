# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Bounded registration of ordinary AGFS merge events after a successful write."""

from contextvars import Context
from unittest.mock import Mock

import pytest
from pyagfs.exceptions import AGFSClientError
from requests.exceptions import ReadTimeout

from commit.outbox_scope import capture_outbox_events, current_outbox_events
from commit.outbox_store import OutboxPublishOutcomeUnknownError, OutboxStore
from core.errors import OperationDeadlineExceededError
from core.operation_deadline import operation_deadline_at
from fs.agfs_adapter.client import AGFSUnclassifiedError
from index.outbox_worker import OutboxWorker
from providers.embedder.mock_embedder import MockEmbedder
from providers.vector_index.in_memory_index import InMemoryVectorIndex
from service.api import MemoryWriteAPI
from tests.unit.commit.test_memory_identity import memory
from tests.unit.commit.test_request_outbox_events import make_runtime, memory_node, request_context
from tests.unit.server.test_extraction_batch_recovery import NoModel


def transport_error(status, message="registration unavailable"):
    """Mirror the SDK wrapping a requests exception in its implicit context."""
    from requests import Response
    from requests.exceptions import RequestException

    try:
        if status == "timeout":
            raise ReadTimeout()
        response = Response()
        response.status_code = status
        response.raise_for_status()
    except RequestException:
        raise AGFSClientError(message)


@pytest.mark.parametrize("fault", ["timeout", 502, 503, 504])
@capture_outbox_events
def test_transient_failure_reuses_original_event_without_rewriting_memory(fault):
    client, fs, _ = make_runtime()
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    fs.write_node(memory_node(ctx, text="Delivered."), ctx)

    events = []
    build = store.build_write_event

    def capture(node):
        event = build(node)
        events.append(event.event_id)
        return event

    moves = []

    def fail_first_move(source, destination):
        if "/.outbox/" in destination:
            moves.append(destination)
            if len(moves) == 1:
                transport_error(fault)

    store.build_write_event = capture
    client.before_mv = fail_first_move
    result = api.write_memory(memory("receiver", content="Repaired."), ctx)
    uri = result["target_uri"]
    assert result["action"] == "merge"
    assert fs.read_node(uri, ctx).metadata["version"] == 2
    (event_id,) = events
    assert moves == [fs._uri_to_agfs_path(uri) + ".outbox/" + event_id + ".json"] * 2
    assert current_outbox_events() == [(uri, event_id)]
    assert store.get_event_status(uri, event_id) == "PENDING"
    worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=fs)
    assert worker.run_once(store, [ctx.account_id])["succeeded"] == 1
    assert worker.run_once(store, [ctx.account_id])["processed"] == 0
    assert store.get_event_status(uri, event_id) == "DONE"


@pytest.mark.parametrize("fault", [403, 404, 409, 429, 500, "unknown", "expired", "persistent", "strict"])
@capture_outbox_events
def test_failed_registration_does_not_report_a_durable_event(fault):
    _, fs, store = make_runtime()
    ctx = request_context()
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    fs.write_node(memory_node(ctx, text="Delivered."), ctx)
    api._writer._require_index_event = fault == "strict"
    attempts = []

    def unavailable(event, *args):
        attempts.append(event.event_id)
        if fault == "unknown":
            raise AGFSUnclassifiedError("timeout")
        transport_error(fault if isinstance(fault, int) else 503)

    store.persist_event = unavailable
    if fault == "strict":
        with pytest.raises(AGFSClientError):
            api.write_memory(memory("receiver"), ctx)
    elif fault == "expired":
        event = store.build_write_event(memory_node(ctx))
        with operation_deadline_at(0), pytest.raises(AGFSClientError):
            store.register_memory_merge(event, ctx)
    else:
        assert api.write_memory(memory("receiver"), ctx)["action"] == "merge"
    assert len(attempts) == (2 if fault == "persistent" else 1)
    assert len(set(attempts)) == 1
    assert current_outbox_events() == []


@capture_outbox_events
def test_retry_finds_existing_event_after_lost_acknowledgement():
    _, fs, store = make_runtime()
    ctx = request_context()
    fs.write_node(memory_node(ctx, text="Delivered."), ctx)
    persist = store.persist_event

    def lost(event, *args):
        # Publish outside this request, so only confirmation can supply the reference.
        Context().run(persist, event, *args)
        assert current_outbox_events() == []
        transport_error("timeout")

    store.persist_event = Mock(side_effect=lost)
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    uri = api.write_memory(memory("receiver"), ctx)["target_uri"]
    store.persist_event.assert_called_once()
    event = store.persist_event.call_args.args[0]
    assert current_outbox_events() == [(uri, event.event_id)]
    assert store.get_event_status(uri, event.event_id) == "PENDING"


@pytest.mark.parametrize("fault", ["timeout", 502, 503, 504])
@capture_outbox_events
def test_create_retries_as_one_atomic_publication_after_lexical_failure(fault):
    client, fs, _ = make_runtime()
    ctx = request_context()
    store = OutboxStore(client, fs, invalidate_lexical_scopes=Mock())
    api = MemoryWriteAPI(fs, NoModel(), store, directory_summary_enabled=False)
    store.register_memory_merge = Mock()
    queue = store._lexical_queue(ctx.account_id)
    attempts = []

    def interrupt(source, destination):
        if destination.startswith(queue + "/"):
            attempts.append(destination)
            transport_error(fault)

    client.before_mv = interrupt
    with pytest.raises(AGFSClientError):
        api.write_memory(memory("receiver"), ctx)
    assert len(attempts) == 1
    assert not any(path.endswith("/content.md") for path in client.files)
    assert current_outbox_events() == []
    assert store.list_pending(ctx.account_id) == []

    client.before_mv = None
    uri = api.write_memory(memory("receiver"), ctx)["target_uri"]
    assert fs.read_node(uri, ctx).metadata["version"] == 1
    ((target, event_id),) = current_outbox_events()
    assert target == uri
    assert store.get_event_status(uri, event_id) == "PENDING"
    store.register_memory_merge.assert_not_called()
    worker = OutboxWorker(InMemoryVectorIndex(16), MockEmbedder(16), fs=fs)
    assert worker.run_once(store, [ctx.account_id])["succeeded"] == 1
    assert worker.run_once(store, [ctx.account_id])["processed"] == 0
    assert store.get_event_status(uri, event_id) == "DONE"


@pytest.mark.parametrize("status", [403, 500])
@pytest.mark.parametrize("probe", [False, True], ids=["publish-readback", "retry-status"])
@capture_outbox_events
def test_unconfirmed_event_absence_prevents_merge_retry(status, probe):
    client, fs, store = make_runtime()
    ctx = request_context()
    node = memory_node(ctx)
    fs.write_node(node, ctx)
    event = store.build_write_event(node)
    target = fs._uri_to_agfs_path(node.uri) + ".outbox/" + event.event_id + ".json"
    reads = []

    def timeout(source, destination):
        if destination == target:
            transport_error("timeout")

    def unavailable(path):
        if path == target:
            reads.append(path)
            if len(reads) == (2 if probe else 1):
                transport_error(status, "resource not found")

    client.before_mv = timeout
    client.before_read = unavailable
    store.persist_event = Mock(wraps=store.persist_event)
    with pytest.raises(AGFSClientError if probe else OutboxPublishOutcomeUnknownError):
        store.register_memory_merge(event, ctx)
    store.persist_event.assert_called_once_with(event)
    assert current_outbox_events() == []


@pytest.mark.parametrize("published", [False, True])
@capture_outbox_events
def test_merge_retry_respects_remaining_lease_budget_and_status_read_deadline(monkeypatch, published):
    _, fs, store = make_runtime()
    ctx = request_context()
    node = memory_node(ctx)
    fs.write_node(node, ctx)
    event = store.build_write_event(node)
    clock = Mock(return_value=100.0)
    monkeypatch.setattr("core.operation_deadline.monotonic", clock)
    store.processing_lock = Mock(wraps=store.processing_lock)
    persist = store.persist_event
    status = store.get_event_status

    def interrupted(event):
        if published:
            Context().run(persist, event)
        transport_error("timeout")

    def delayed_status(uri, event_id):
        result = status(uri, event_id)
        clock.return_value = 102.0
        return result

    store.get_event_status = delayed_status
    store.persist_event = Mock(side_effect=interrupted)
    with operation_deadline_at(101.0):
        if published:
            store.register_memory_merge(event, ctx)
            assert current_outbox_events() == [(node.uri, event.event_id)]
        else:
            with pytest.raises(OperationDeadlineExceededError):
                store.register_memory_merge(event, ctx)
            assert current_outbox_events() == []
    store.processing_lock.assert_called_once_with(node.uri, timeout_seconds=1.0)
    store.persist_event.assert_called_once_with(event)
