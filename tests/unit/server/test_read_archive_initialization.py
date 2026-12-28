"""Transient dependency failures must not poison service-wide caches."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import pytest

from core.models import ContextNode, RequestContext
from providers.unified_config import OgMemConfig
from retrieval.context_reader import ContextReader
from server.memory_service import MemoryService

CTX = RequestContext("acct", "user", "agent", "session", "trace")


def concurrent_retry(get):
    barrier = Barrier(8, timeout=5)

    def retry(_):
        barrier.wait()
        return get()

    with ThreadPoolExecutor(max_workers=8) as callers:
        results = list(callers.map(retry, range(8)))
    assert results[0] is not None
    assert all(result is results[0] for result in results)
    return results[0]


@pytest.mark.parametrize("failure", ["storage", "missing", "reader"])
def test_read_api_retries_with_one_shared_reader(monkeypatch, failure):
    service = MemoryService(config=OgMemConfig(), defer_start=True)
    service._embedder = Mock()
    service._vector_index = Mock()
    service._get_relation_store = Mock(return_value=None)
    service._start_outbox_worker = Mock()
    uri = "ctx://acct/users/user/memories/events/release"
    fs = Mock(dreaming_enabled=False)
    fs.read_node.return_value = ContextNode(uri, "MEMORY", "event", 2, "user:user", "", "", "ready")
    service._get_context_fs = Mock(return_value=fs)
    if failure == "reader":
        monkeypatch.setattr("server.memory_service.ContextReader", Mock(
            side_effect=[RuntimeError("reader unavailable"), ContextReader(fs)],
        ))
    else:
        service._get_context_fs.side_effect = [None if failure == "missing" else RuntimeError("offline"), fs]

    with pytest.raises(RuntimeError):
        service.get_read_api()
    assert service._read_api is None
    api = concurrent_retry(lambda: service.get_read_api(start_outbox_worker=False))
    service._start_outbox_worker.assert_not_called()
    assert service.get_read_api() is api
    service._start_outbox_worker.assert_called_once()
    assert service._get_context_fs.call_count == 2
    assert api._pipeline._context_reader is api._read_service
    assert api.read_memory(uri, CTX).content_excerpt == "ready"


def test_sql_archive_retries_through_existing_session_manager(monkeypatch):
    config = OgMemConfig(storage_backend="sql", sql_connection_string="host=synthetic dbname=test")
    service = MemoryService(config=config, defer_start=True)
    service._sql_pool = pool = Mock()
    store = Mock()
    store.read_archive.return_value = object()
    factory = Mock(side_effect=[RuntimeError("schema unavailable"), store])
    monkeypatch.setattr("session.sql_archive_store.SQLSessionArchiveStore", factory)
    manager = service.get_session_manager()

    def read():
        return manager.read_archive_for_recovery(CTX.session_id, "archive", CTX)

    assert read() is None
    assert service._archive_store is None
    assert concurrent_retry(read) is store.read_archive.return_value
    assert service._get_archive_store() is store
    assert factory.call_count == 2
    assert all(call.kwargs == {"pool": pool} for call in factory.call_args_list)
    pool.close_all.assert_not_called()
    assert service.shutdown()
    pool.close_all.assert_called_once()


def test_vector_free_reader_failure_does_not_publish_fts(monkeypatch):
    service = MemoryService(config=OgMemConfig(retrieval_mode="vector_free"), defer_start=True)
    fs = object()
    service._get_context_fs = Mock(return_value=fs)
    monkeypatch.setattr("server.memory_service.ContextReader", Mock(
        side_effect=[RuntimeError("reader unavailable"), ContextReader(fs)],
    ))

    with pytest.raises(RuntimeError, match="reader unavailable"):
        service.get_read_api(start_outbox_worker=False)
    assert service._read_api is service._agfs_fts is None
    api = service.get_read_api(start_outbox_worker=False)
    assert service._agfs_fts is not None
    assert service._agfs_fts is api._pipeline.fts
