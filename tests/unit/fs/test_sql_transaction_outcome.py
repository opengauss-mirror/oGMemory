"""The SQL adapter reports only confirmed write outcomes."""

from contextlib import nullcontext
from unittest.mock import MagicMock, Mock

import pytest
from psycopg2 import Error

from core.errors import before_persistent_write
from fs.sql_adapter.pool import sql_transaction_outcome, sql_write_settled


class SerializationFailure(Error):
    pgcode = "40001"


@pytest.mark.parametrize(
    ("stage", "error", "settled"),
    [
        ("before_write", OSError, True),
        ("before_commit", ValueError, True),
        ("commit", SerializationFailure, True),
        ("commit", TimeoutError, False),
    ],
)
def test_sql_write_settlement(stage, error, settled):
    conn = Mock()
    failure = error("injected transaction failure")
    if stage == "commit":
        conn.commit.side_effect = failure

    with pytest.raises(error) as caught:
        if stage == "before_write":
            with before_persistent_write():
                raise failure
        else:
            with sql_transaction_outcome(conn):
                if stage == "before_commit":
                    raise failure

    assert caught.value is failure
    assert sql_write_settled(caught.value) is settled
    if stage == "before_write":
        conn.rollback.assert_not_called()
    else:
        conn.rollback.assert_called_once_with()


def test_intermediate_commit_does_not_obscure_confirmed_later_rollback():
    conn = Mock()
    with pytest.raises(ValueError) as caught, sql_transaction_outcome(conn) as commit:
        commit()
        raise ValueError("next batch failed")

    conn.commit.assert_called_once_with()
    conn.rollback.assert_called_once_with()
    assert sql_write_settled(caught.value) is True


@pytest.mark.parametrize('rollback_fails', [False, True])
def test_lexical_failed_statement_releases_or_retires_connection(make_admission, tmp_path, rollback_fails):
    from providers.lexical_index.sql_index import SQLNativeProjectionStore
    from service.migration.executor import ExecutorStore

    gate = ExecutorStore.for_workspace(tmp_path)
    admission = make_admission(gate)
    index = object.__new__(SQLNativeProjectionStore)
    index._shared_pool = MagicMock()
    index._closed = index._closing = False
    conn = index._shared_pool.get_connection.return_value
    index._ensure_compatible = Mock(side_effect=SerializationFailure('statement failed'))
    if rollback_fails:
        conn.rollback.side_effect = ConnectionError('rollback disconnected')
    with pytest.raises(ConnectionError if rollback_fails else SerializationFailure):
        admission.guard(index).mark_all_scopes_dirty()
    if rollback_fails:
        index._shared_pool.discard_connection.assert_called_once_with(conn)
        index._shared_pool.return_connection.assert_not_called()
    else:
        index._shared_pool.discard_connection.assert_not_called()
        index._shared_pool.return_connection.assert_called_once_with(conn)
    with gate._connection() as db:
        assert db.execute('SELECT count(*) FROM operations').fetchone()[0] == int(rollback_fails)


@pytest.mark.parametrize('settled', [False, True])
def test_archive_result_preserves_uncertain_commit(make_admission, tmp_path, settled):
    from core.models import RequestContext
    from service.migration.executor import ExecutorStore
    from session.sql_archive_store import SQLSessionArchiveStore

    class CompletionUnknown(Error):
        pgcode = '40003'

    gate = ExecutorStore(tmp_path / 'gate.db', 'archive')
    admission = make_admission(gate)
    archive = object.__new__(SQLSessionArchiveStore)
    conn = MagicMock()
    conn.commit.side_effect = (SerializationFailure if settled else CompletionUnknown)('commit response')
    archive._get_connection = lambda: conn
    archive._return_connection = Mock()
    archive._dialect = Mock()
    ctx = RequestContext('acme', 'alice', 'agent', 'session', 'trace')
    result = admission.guard(archive).write_archive('session', 'overview', 'abstract', [], ctx)
    assert not result.success and 'commit response' in result.error
    conn.rollback.assert_called_once_with()
    gate.enter('snapshot', mode='export')
    if settled:
        gate.wait_drained('snapshot', 0)
    else:
        with pytest.raises(TimeoutError):
            gate.wait_drained('snapshot', 0)


@pytest.mark.parametrize('adapter', ['relations', 'trace', 'vector'])
@pytest.mark.parametrize('stage', ['validation', 'statement', 'commit', 'rollback'])
def test_sql_adapter_guard_retains_only_unconfirmed_writes(make_admission, tmp_path, adapter, stage):
    from core.errors import AccessDeniedError
    from core.models import IndexRecord, RelationEdge, RequestContext
    from core.projection_ownership import projection_owner
    from fs.sql_adapter.sql_trace_store import SQLTraceEventStore
    from providers.relation_store.sql_relation_store import SQLRelationStore
    from providers.vector_index.opengauss_index import OpenGaussVectorIndex
    from service.migration.executor import ExecutorStore

    gate = ExecutorStore.for_workspace(tmp_path)
    admission = make_admission(gate)
    pool = MagicMock()
    conn = pool.get_connection.return_value
    statement_error = SerializationFailure('statement rolled back')
    if stage == 'commit':
        conn.commit.side_effect = TimeoutError('commit response lost')
    elif stage != 'validation':
        conn.cursor.return_value.__enter__.return_value.execute.side_effect = statement_error
        if stage == 'rollback':
            conn.rollback.side_effect = ConnectionError('rollback response lost')

    if adapter == 'relations':
        store = object.__new__(SQLRelationStore)
    elif adapter == 'trace':
        store = object.__new__(SQLTraceEventStore)
    else:
        store = object.__new__(OpenGaussVectorIndex)
        store._table_name = 'vectors'
    store._init_pool(pool, None, 1)
    admission.guard(store)

    ctx = RequestContext('acme', 'alice', 'agent', 'session', 'test')
    uri = 'ctx://acme/users/alice/memories/example'
    error = {
        'validation': AccessDeniedError if adapter == 'relations' else ValueError,
        'statement': SerializationFailure,
        'commit': TimeoutError,
        'rollback': ConnectionError,
    }[stage]
    projection = projection_owner(lambda: None) if stage != 'commit' else nullcontext()
    with pytest.raises(error) as failure, projection:
        if adapter == 'relations':
            source = uri.replace('/alice/', '/other/') if stage == 'validation' else uri
            store.upsert_edges([RelationEdge(source, uri, 'SEQUENCE', 1, 'test')], ctx)
        elif adapter == 'trace':
            pool.sql_dialect.insert_trace_event.side_effect = (
                None if stage == 'commit' else statement_error
            )
            pool.sql_dialect.insert_trace_event.return_value = (True, ('event', uri, None, None, None, None, None, 1))
            store.insert(event_id='' if stage == 'validation' else 'event', account_id='acme', owner_space='user:alice',
                         agent_id='agent', session_id='session', hook_type='turn_end', content={})
        else:
            vector = ['invalid'] if stage == 'validation' else [0.1]
            store.upsert([IndexRecord('example', uri, 0, 'text', {}, {'_embedding': vector})])

    assert sql_write_settled(failure.value) is (stage in {'validation', 'statement'})
    if stage == 'validation':
        conn.rollback.assert_not_called()
        conn.commit.assert_not_called()
    else:
        conn.rollback.assert_called_once_with()
    if stage == 'rollback':
        pool.discard_connection.assert_called_once_with(conn)
        pool.return_connection.assert_not_called()
    else:
        pool.discard_connection.assert_not_called()
        if stage == 'validation' and adapter != 'vector':
            pool.get_connection.assert_not_called()
        else:
            pool.return_connection.assert_called_once_with(conn)
    with gate._connection() as db:
        assert db.execute('SELECT count(*) FROM operations').fetchone()[0] == int(stage in {'commit', 'rollback'})
