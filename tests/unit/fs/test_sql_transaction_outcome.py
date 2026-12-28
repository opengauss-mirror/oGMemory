"""The SQL adapter reports only confirmed write outcomes."""

from contextlib import nullcontext
from unittest.mock import MagicMock, Mock

import pytest
from psycopg2 import Error

from core.errors import AccessDeniedError, before_persistent_write
from core.models import IndexRecord, RelationEdge, RequestContext
from core.projection_ownership import projection_owner
from fs.sql_adapter.pool import sql_transaction_outcome, sql_write_settled
from fs.sql_adapter.postgresql_dialect import PostgreSQLDialect
from fs.sql_adapter.sql_trace_store import SQLTraceEventStore
from providers.relation_store.sql_relation_store import SQLRelationStore
from providers.vector_index.opengauss_index import OpenGaussVectorIndex
from service.migration.executor import ExecutorStore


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


_TEST_URI = 'ctx://acme/users/alice/memories/example'


def _upsert_edge(store, invalid):
    source = _TEST_URI.replace('/alice/', '/other/') if invalid else _TEST_URI
    ctx = RequestContext('acme', 'alice', 'agent', 'session', 'test')
    store.upsert_edges([RelationEdge(source, _TEST_URI, 'SEQUENCE', 1, 'test')], ctx)


def _insert_trace(store, invalid):
    store.insert(event_id='' if invalid else 'event', account_id='acme', owner_space='user:alice',
                 agent_id='agent', session_id='session', hook_type='turn_end', content={})


def _upsert_vector(store, invalid):
    store._table_name = 'vectors'
    vector = ['invalid'] if invalid else [0.1]
    store.upsert([IndexRecord('example', _TEST_URI, 0, 'text',
                              {'account_id': 'acme', 'owner_space': 'user:alice'}, {'_embedding': vector})])


@pytest.mark.parametrize(
    ('adapter', 'operation', 'write_sql', 'validation_error', 'borrows_on_rejection'),
    [
        pytest.param(
            SQLRelationStore, _upsert_edge, 'INSERT INTO relation_edges', AccessDeniedError, False, id='relations',
        ),
        pytest.param(
            SQLTraceEventStore, _insert_trace, 'INSERT INTO trace_events', ValueError, False, id='trace',
        ),
        pytest.param(
            OpenGaussVectorIndex, _upsert_vector, 'MERGE INTO vectors', ValueError, True, id='vector',
        ),
    ],
)
@pytest.mark.parametrize('stage', ['validation', 'write_statement', 'commit', 'rollback'])
def test_sql_adapter_guard_retains_only_unconfirmed_writes(
    make_admission, tmp_path, adapter, operation, write_sql, validation_error, borrows_on_rejection, stage,
):
    gate = ExecutorStore.for_workspace(tmp_path)
    admission = make_admission(gate)
    pool = MagicMock()
    pool.sql_dialect = PostgreSQLDialect()
    conn = pool.get_connection.return_value
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ('event', _TEST_URI, None, None, None, None, None, 1)
    write_attempts = []

    def execute(sql, params=None):
        if sql.lstrip().startswith(write_sql):
            write_attempts.append(sql)
            if stage in {'write_statement', 'rollback'}:
                raise SerializationFailure('write statement failed')

    cursor.execute.side_effect = execute
    if stage == 'commit':
        conn.commit.side_effect = TimeoutError('commit response lost')
    if stage == 'rollback':
        conn.rollback.side_effect = ConnectionError('rollback response lost')

    store = object.__new__(adapter)
    store._init_pool(pool, None, 1)
    admission.guard(store)

    error = {
        'validation': validation_error,
        'write_statement': SerializationFailure,
        'commit': TimeoutError,
        'rollback': ConnectionError,
    }[stage]
    projection = projection_owner(lambda: None) if stage != 'commit' else nullcontext()
    with pytest.raises(error) as failure, projection:
        operation(store, stage == 'validation')

    assert len(write_attempts) == int(stage != 'validation')
    assert sql_write_settled(failure.value) is (stage in {'validation', 'write_statement'})
    if stage == 'commit':
        conn.commit.assert_called_once_with()
    else:
        conn.commit.assert_not_called()
    if stage == 'validation':
        conn.rollback.assert_not_called()
    else:
        conn.rollback.assert_called_once_with()
    if stage == 'rollback':
        assert isinstance(failure.value.__cause__, SerializationFailure)
        pool.discard_connection.assert_called_once_with(conn)
        pool.return_connection.assert_not_called()
    else:
        pool.discard_connection.assert_not_called()
        if stage == 'validation' and not borrows_on_rejection:
            pool.get_connection.assert_not_called()
        else:
            pool.return_connection.assert_called_once_with(conn)
    with gate._connection() as db:
        assert db.execute('SELECT count(*) FROM operations').fetchone()[0] == int(stage in {'commit', 'rollback'})


@pytest.fixture
def guarded_trace(make_admission, tmp_path):
    gate = ExecutorStore.for_workspace(tmp_path)
    pool = MagicMock()
    store = object.__new__(SQLTraceEventStore)
    store._init_pool(pool, None, 1)
    return gate, make_admission(gate).guard(store), pool


@pytest.mark.parametrize(
    ('method', 'params'),
    [
        ('list_pending_skill_accounts', {'limit': 0}),
        ('read_skill_trace_event_page',
         {'account_id': 'acme', 'evidence_uri': _TEST_URI, 'after_ordinal': -1, 'limit': 1}),
    ],
)
def test_trace_query_rejects_invalid_arguments_before_borrowing(guarded_trace, method, params):
    gate, store, pool = guarded_trace

    with pytest.raises(ValueError):
        getattr(store, method)(**params)

    pool.get_connection.assert_not_called()
    with gate._connection() as db:
        assert db.execute('SELECT count(*) FROM operations').fetchone()[0] == 0


@pytest.mark.parametrize(
    ('query_fails', 'rollback_fails'),
    [(True, False), (True, True), (False, True)],
)
def test_trace_discovery_releases_permit_only_after_confirmed_rollback(guarded_trace, query_fails, rollback_fails):
    gate, store, pool = guarded_trace
    conn = pool.get_connection.return_value
    cursor = conn.cursor.return_value.__enter__.return_value
    if query_fails:
        cursor.execute.side_effect = TimeoutError('account discovery timed out')
    if rollback_fails:
        conn.rollback.side_effect = ConnectionError('rollback disconnected')

    with pytest.raises(ConnectionError if rollback_fails else TimeoutError):
        store.list_pending_skill_accounts()

    assert cursor.execute.call_count == 1
    assert cursor.execute.call_args.args[0].startswith('SELECT account_id FROM skill_work_accounts')
    conn.commit.assert_not_called()
    conn.rollback.assert_called_once_with()
    if rollback_fails:
        pool.discard_connection.assert_called_once_with(conn)
        pool.return_connection.assert_not_called()
    else:
        pool.return_connection.assert_called_once_with(conn)
        pool.discard_connection.assert_not_called()
    with gate._connection() as db:
        assert db.execute('SELECT count(*) FROM operations').fetchone()[0] == int(rollback_fails)
