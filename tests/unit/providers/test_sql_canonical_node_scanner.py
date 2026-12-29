from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from fs.sql_adapter.node_scanner import SQLCanonicalNodeScanner
from index.index_record_builder import build_index_records


class _Cursor:
    def __init__(self, rows):
        self.rows = rows
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _Connection:
    closed = 0

    def __init__(self, rows):
        self.cursor_value = _Cursor(rows)
        self.rollbacks = 0

    def cursor(self):
        return self.cursor_value

    def rollback(self):
        self.rollbacks += 1


class _Pool:
    def __init__(self, rows):
        self.connection = _Connection(rows)
        self.returns = 0

    def get_connection(self, *, validate=True):
        assert validate is False
        return self.connection

    def return_connection(self, connection):
        assert connection is self.connection
        self.returns += 1


def test_migration_rebuild_matches_sql_backfill_creation_time():
    from service.migration.rebuild import records_for_node
    from service.migration.records import normalize_node

    created = datetime(2026, 1, 1, 12, tzinfo=UTC)
    row = ("ctx://acme/users/alice/memories/events/trip", "MEMORY", "event", 2,
           "user:alice", "Trip", "", "Alpine trip", {}, created, 2)
    keys = ("uri", "context_type", "category", "level", "owner_space", "abstract",
            "overview", "content", "metadata", "created_at", "version")
    record = dict(zip(keys, row), account_id="acme", status="ACTIVE", updated_at=created)
    scanner = SQLCanonicalNodeScanner(_Pool([row]))
    node, = scanner.scan_active_nodes(account_id="acme", owner_spaces=["user:alice"], page_size=10)
    rebuilt = records_for_node(normalize_node(record))
    for records in (rebuilt, build_index_records(node)):
        assert {(r.metadata["node_created_at"], r.metadata["canonical_revision"]) for r in records} == {
            (created.isoformat(), 2)
        }
    record.update(created_at=datetime(2025, 6, 1, tzinfo=UTC), metadata={"_storage_created_at": created.isoformat()})
    rebuilt = records_for_node(normalize_node(record))
    assert {r.metadata["node_created_at"] for r in rebuilt} == {created.isoformat()}


def test_directory_projection_matches_sql_backfill_creation_time():
    from core.models import OutboxEvent, RequestContext
    from index.directory_event_handler import DirectoryEventHandler
    from tests.unit.index.test_directory_event_handler import _MockEmbedder, _MockFS, _MockLLM, _MockVectorIndex

    uri = "ctx://acme/users/alice/memories/"
    created = datetime(2026, 1, 1, 12, tzinfo=UTC)
    pool = _Pool([(uri, "MEMORY", "memories", 0, "user:alice", "summary", "overview", "",
                   {"node_type": "directory", "created_at": "2025-01-01"}, created, 2)])
    node, = SQLCanonicalNodeScanner(pool).scan_active_nodes(account_id="acme", owner_spaces=["user:alice"], page_size=10)
    fs, index = _MockFS(), _MockVectorIndex()
    fs.read_node = Mock(return_value=node)
    handler = DirectoryEventHandler(fs, _MockLLM(), _MockEmbedder(), index)
    event = OutboxEvent("dir", "UPSERT_DIRECTORY", uri, {}, "PENDING", 0)
    assert handler.process_directory_event(event, RequestContext("acme", "alice", "main", "s", "t")).success
    live = {r.level: r.metadata["node_created_at"] for r in index.upserted_records}
    backfill = {r.level: r.metadata["node_created_at"] for r in build_index_records(node)}
    assert live == backfill == {0: created.isoformat(), 1: created.isoformat()}


def test_scanner_pages_active_nodes_by_owner_space_without_uri_shape_assumptions():
    pool = _Pool(
        [
            (
                "ctx://acct/resources/guide",
                "RESOURCE",
                "resource",
                2,
                "agent_main",
                "guide",
                "",
                "BM25 setup",
                '{"source":"docs","version":1,"expected_version":3,"_expected_version":4}',
                datetime(2026, 1, 1, 12, tzinfo=UTC),
                2,
            )
        ]
    )
    scanner = SQLCanonicalNodeScanner(pool)

    nodes = list(
        scanner.scan_active_nodes(
            account_id="acct",
            owner_spaces=["agent_main"],
            page_size=100,
        )
    )

    assert [node.uri for node in nodes] == ["ctx://acct/resources/guide"]
    assert nodes[0].metadata == {"source": "docs", "version": 2, "_storage_created_at": "2026-01-01 12:00:00+00:00"}
    select = next(
        (sql, params)
        for sql, params in pool.connection.cursor_value.executed
        if "FROM context_nodes" in sql
    )
    assert "metadata, created_at, version" in select[0]
    assert "status='ACTIVE'" in select[0]
    assert select[1][1] == ["agent_main"]
    assert any(
        params == ("statement_timeout", "30000")
        for _sql, params in pool.connection.cursor_value.executed
    )
    assert pool.returns == 1


def test_projection_quiescence_blocks_only_runnable_events():
    pool = _Pool([(1,)])
    scanner = SQLCanonicalNodeScanner(pool)

    assert scanner.projection_is_quiescent(account_id="acct") is False

    query, params = next(
        (sql, params)
        for sql, params in pool.connection.cursor_value.executed
        if "FROM outbox_events" in sql
    )
    assert "'PENDING','PROCESSING'" in query
    assert "FAILED" not in query
    assert params == ("acct", "EXTRACT_AGENT_MEMORY", "PROJECT_GRAPH", "ASSESS_TRACE", "REBUILD_UTILITY")
    assert any(
        params == ("statement_timeout", "30000")
        for _sql, params in pool.connection.cursor_value.executed
    )
    assert pool.connection.rollbacks == 1
    assert pool.returns == 1


def test_projection_quiescence_allows_account_without_unfinished_events():
    pool = _Pool([])

    assert SQLCanonicalNodeScanner(pool).projection_is_quiescent(account_id="acct")


def test_projection_quiescence_preserves_query_error_when_rollback_fails():
    pool = _Pool([])
    pool.connection.cursor_value.execute = lambda *_args: (_ for _ in ()).throw(
        RuntimeError("query-original")
    )
    pool.connection.rollback = lambda: (_ for _ in ()).throw(
        RuntimeError("rollback-secondary")
    )

    try:
        SQLCanonicalNodeScanner(pool).projection_is_quiescent(account_id="acct")
    except RuntimeError as exc:
        assert str(exc) == "query-original"
    else:
        raise AssertionError("projection check should propagate query failure")


def test_scanner_preserves_query_error_when_rollback_also_fails():
    pool = _Pool([])

    def fail_execute(_sql, _params=None):
        raise RuntimeError("query-original")

    pool.connection.cursor_value.execute = fail_execute
    pool.connection.rollback = lambda: (_ for _ in ()).throw(
        RuntimeError("rollback-masked")
    )

    scanner = SQLCanonicalNodeScanner(pool)
    try:
        list(
            scanner.scan_active_nodes(
                account_id="acct",
                owner_spaces=["user_u1"],
                page_size=10,
            )
        )
    except RuntimeError as exc:
        assert str(exc) == "query-original"
    else:
        raise AssertionError("scanner query should fail")


def test_scanner_streams_scopes_larger_than_the_old_total_node_limit():
    rows = [
        (
            f"ctx://acct/resources/{index:05d}",
            "RESOURCE",
            "resource",
            2,
            "agent_main",
            "",
            "",
            "content",
            {},
            None,
            1,
        )
        for index in range(10_001)
    ]
    scanner = SQLCanonicalNodeScanner(_Pool(rows))

    nodes = list(
        scanner.scan_active_nodes(
            account_id="acct",
            owner_spaces=["agent_main"],
            page_size=500,
        )
    )

    assert len(nodes) == 10_001
