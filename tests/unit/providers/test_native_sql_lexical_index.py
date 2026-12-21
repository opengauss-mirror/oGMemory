from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing, contextmanager, nullcontext

import pytest

from core.default_lexical_analyzer import DefaultLexicalAnalyzer
from core.lexical import (
    DEFAULT_MAX_DOCUMENT_CHARS,
    LexicalRecord,
    lexical_text_digest,
)
from core.models import IndexRecord
from providers.composite_index import CompositeProjectionWriter
from providers.lexical_index.native_sql_index import (
    DatabaseNativeLexicalIndex,
    OpenGaussLexicalIndex,
    _validate_native_table_prefix,
)
from providers.lexical_index.sql_index import _schema_lock_key
from providers.lexical_index.sqlite_index import SQLiteLexicalIndex


class FakeCursor:
    def __init__(self, *, one=None, rows=(), version="openGauss-lite 7.0.0-RC3 build test"):
        self.version = version
        self.one = one
        self.rows = list(rows)
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        if self.executed[-1][0] == "SELECT version()":
            return (self.version,)
        return self.one

    def fetchall(self):
        return list(self.rows)


class FakeConnection:
    closed = 0

    def __init__(self, cursor):
        self.cursor_value = cursor
        self.commits = 0
        self.rollbacks = 0
        self.closes = 0

    def cursor(self):
        return self.cursor_value

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closes += 1
        self.closed = 1


def _index(cursor):
    index = OpenGaussLexicalIndex.__new__(OpenGaussLexicalIndex)
    index._table = "lex"
    index._provider_name = "opengauss_native"
    index._query_timeout_ms = 5000
    index._max_query_chars = 32_768
    index._connect_timeout_seconds = 10
    index._operation_timeout_ms = 300000
    index._analyzer = DefaultLexicalAnalyzer()
    index._max_query_terms = 64
    index._limit_metrics_lock = threading.Lock()
    index._query_truncations = 0
    index._engine = "opengauss_bm25"
    index._query_count = 0
    index._query_seconds_total = 0.0
    index._last_query_seconds = 0.0
    index._max_query_seconds = 0.0
    index._metrics_lock = threading.Lock()
    index._last_error = None
    index._bm25_topk = None
    index._bm25_k1 = None
    index._bm25_b = None
    index._bm25_taat = None
    connection = FakeConnection(cursor)
    index._borrow = lambda: connection
    index._return = lambda _connection: None
    return index, connection


def test_native_identifiers_reject_sql_fragments_and_oversized_prefixes():
    assert _validate_native_table_prefix("x" * 39) == "x" * 39
    with pytest.raises(ValueError, match="39 ASCII characters"):
        _validate_native_table_prefix("x" * 40)


def test_native_provider_rejects_shared_pool_without_matching_timeouts():
    class UnsafePool:
        connect_timeout_seconds = None
        session_statement_timeout_ms = None

    with pytest.raises(ValueError, match="shared native lexical pools"):
        OpenGaussLexicalIndex(
            connection_string="postgres://unused",
            pool=UnsafePool(),
            connect_timeout_seconds=10,
            operation_timeout_ms=300000,
        )


def test_native_provider_rejects_invalid_query_character_bound():
    with pytest.raises(ValueError, match="max_query_chars"):
        OpenGaussLexicalIndex(
            connection_string="postgres://unused",
            max_query_chars=0,
        )


def test_native_record_projection_bounds_content():
    index = DatabaseNativeLexicalIndex.__new__(DatabaseNativeLexicalIndex)
    index._max_document_chars = 5
    index._limit_metrics_lock = threading.Lock()
    index._document_truncations = 0
    record = LexicalRecord(
        id="m1",
        uri="ctx://acct/m1",
        level=0,
        text="database retrieval",
        account_id="acct",
        owner_space="user:u1",
        metadata={},
    )

    prepared = index._prepare_record(record)

    assert prepared.content == "datab"
    metadata = json.loads(prepared.metadata_json)
    assert metadata["l0_prefix_digest"] == lexical_text_digest("datab")
    assert metadata["abstract_digest"] == lexical_text_digest(record.text)
    assert index._document_truncations == 1


def test_native_query_bound_only_rewrites_queries_over_limit():
    index = DatabaseNativeLexicalIndex.__new__(DatabaseNativeLexicalIndex)
    index._analyzer = DefaultLexicalAnalyzer()
    index._max_query_terms = 2
    index._max_query_chars = 100
    index._limit_metrics_lock = threading.Lock()
    index._query_truncations = 0

    assert index._bounded_query("Coffee, please!") == "Coffee, please!"
    assert index._bounded_query("one two three") == "one two"
    assert index._query_truncations == 1


def test_native_query_bound_limits_input_before_analysis():
    class RecordingAnalyzer:
        def __init__(self):
            self.input_length = 0

        def analyze_query(self, query):
            self.input_length = len(query)
            return [query]

    index = DatabaseNativeLexicalIndex.__new__(DatabaseNativeLexicalIndex)
    index._analyzer = RecordingAnalyzer()
    index._max_query_terms = 64
    index._max_query_chars = 8
    index._limit_metrics_lock = threading.Lock()
    index._query_truncations = 0

    assert index._bounded_query("x" * 100) == "x" * 8
    assert index._analyzer.input_length == 8
    assert index._query_truncations == 1


def test_native_query_bound_limits_unicode_expansion_after_analysis():
    index = DatabaseNativeLexicalIndex.__new__(DatabaseNativeLexicalIndex)
    index._analyzer = DefaultLexicalAnalyzer()
    index._max_query_terms = 1
    index._max_query_chars = 4
    index._limit_metrics_lock = threading.Lock()
    index._query_truncations = 0

    assert index._bounded_query("\ufb03\ufb03 x") == "ffif"
    assert index._query_truncations == 1


@pytest.mark.parametrize(
    ("catalog_row", "expected"),
    [((True, True), True), ((True, False), False), ((False, True), False)],
)
def test_bm25_capability_requires_access_method_and_operator(catalog_row, expected):
    cursor = FakeCursor(one=catalog_row)
    index, _ = _index(cursor)

    assert index._database_supports_bm25() is expected
    sql, _ = cursor.executed[-1]
    assert "am.amname='bm25'" in sql
    assert "opr.oprname='<&>'" in sql
    assert "pg_operator_is_visible(opr.oid)" in sql


@pytest.mark.parametrize("version", [
    "openGauss-lite 7.0.0-RC3 build 2b515af1",
    "openGauss 7.0.0 build 2397a86f",
    "openGauss-lite 7.0.1 build test",
    "openGauss 8.0.0-RC1 build test",
])
def test_bm25_capability_accepts_supported_server_versions(version):
    cursor = FakeCursor(one=(True, True), version=version)
    index, _ = _index(cursor)

    assert index._database_supports_bm25()


def test_provider_fails_when_native_bm25_is_unavailable():
    index = OpenGaussLexicalIndex.__new__(OpenGaussLexicalIndex)
    index._database_supports_bm25 = lambda: False

    with pytest.raises(RuntimeError, match="native BM25"):
        index._ensure_schema()


def test_provider_fails_when_created_bm25_index_is_not_ready(monkeypatch):
    index = OpenGaussLexicalIndex.__new__(OpenGaussLexicalIndex)
    index._database_supports_bm25 = lambda: True
    index._create_bm25_index = lambda: None
    index._native_projection_health = lambda: {
        "schema_compatible": True,
        "index_ready": False,
    }
    monkeypatch.setattr(
        "providers.lexical_index.native_sql_index.SQLNativeProjectionStore._ensure_schema",
        lambda _self: None,
    )

    with pytest.raises(RuntimeError, match="post-create validation"):
        index._ensure_schema()


def test_native_metadata_upgrade_advances_dirty_generation():
    cursor = FakeCursor()
    index, conn = _index(cursor)
    index._max_document_chars = 1024
    identity = (index._schema_version, index._schema_identity)
    cursor.fetchone = iter([(42,), identity, (2,), identity, (1,), (6,), (1,)]).__next__
    index._create_schema(conn)
    assert any("ADD COLUMN" in sql and "metadata_version" in sql for sql, _ in cursor.executed)
    for column in ("metadata_version", "metadata_generation"):
        assert any("lex_scope_epochs" in sql and "ADD COLUMN" in sql and column in sql
                   for sql, _ in cursor.executed)
    assert ("UPDATE lex_metadata SET all_scopes_dirty_generation="
            "GREATEST(all_scopes_dirty_generation, %s), metadata_version=%s WHERE singleton=1",
            (6, 2)) in cursor.executed


@contextmanager
def projection_cursor(dirty_generation):
    class Cursor(sqlite3.Cursor):
        def execute(self, sql, params=()):
            if "indexscan" in sql:
                return super().execute("SELECT record_id,metadata_json,1 FROM lex_docs")
            sql = sql.replace("(doc.metadata_json::jsonb ->> 'text_digest')", "json_extract(doc.metadata_json, '$.text_digest')")
            return super().execute(sql.replace("%s", "?").replace("::jsonb", ""), params)

    with closing(sqlite3.connect(":memory:")) as db:
        cur = db.cursor(Cursor)
        cur.executescript("""
            CREATE TABLE lex_metadata(singleton,all_scopes_dirty_generation);
            CREATE TABLE lex_scope_epochs(account_id,owner_space,rebuild_generation,dirty_generation,
                                          metadata_version DEFAULT 1,metadata_generation DEFAULT 0);
            CREATE TABLE lex_docs(record_id,uri,account_id,owner_space,context_type,category,
                                  level,metadata_json,content,projection_generation);
            CREATE TABLE lex_tombstones(account_id,record_id,projection_generation);
            CREATE TABLE lex_scope_tombstones(account_id,owner_space,projection_generation);
        """)
        cur.execute("INSERT INTO lex_metadata VALUES (1,%s)", (dirty_generation,))
        yield cur


def test_rolling_upgrade_requires_metadata_for_latest_scope_rebuild(monkeypatch):
    with projection_cursor(6) as cur:
        index, conn = _index(cur)
        conn.cursor = lambda: nullcontext(cur)
        index._borrow_unscoped = lambda: conn
        monkeypatch.setattr("providers.lexical_index.sql_index.bind_index_scope", lambda *_: None)
        scope = ("acct", "user:u1")
        cur.execute("INSERT INTO lex_scope_epochs(account_id,owner_space,rebuild_generation,dirty_generation) "
                    "VALUES (%s,%s,7,0)", scope)
        assert index.ready_scopes("acct", ["user:u1"]) == frozenset()
        index._upsert_scope_epoch(cur, *scope, rebuild_generation=9, dirty_generation=0)
        assert index.ready_scopes("acct", ["user:u1"]) == {"user:u1"}
        cur.execute("UPDATE lex_scope_epochs SET rebuild_generation=11")
        assert index.ready_scopes("acct", ["user:u1"]) == frozenset()
        index._ensure_scope_epoch_exists(cur, "acct", "user:empty")
        index._upsert_scope_epoch(cur, "acct", "user:empty", rebuild_generation=13, dirty_generation=0)
        assert index.ready_scopes("acct", ["user:empty"]) == {"user:empty"}
        record = LexicalRecord(id="m1", uri="ctx://acct/m1", level=0, text="trail",
                               account_id="acct", owner_space="user:empty", metadata={})
        index._max_document_chars = 1024
        prepared = index._prepare_record(record)
        assert index._upsert_doc(cur, record=record, metadata_json=prepared.metadata_json,
                                 content=prepared.content, generation=14)
        assert index.ready_scopes("acct", ["user:empty"]) == {"user:empty"}


def test_native_schema_identity_includes_document_storage_limit():
    index = OpenGaussLexicalIndex.__new__(OpenGaussLexicalIndex)
    index._engine = "opengauss_bm25"
    index._max_document_chars = 5
    first = index._schema_identity
    index._max_document_chars = 500

    assert index._schema_identity != first


def test_bm25_index_creation_uses_native_access_method():
    cursor = FakeCursor()
    index, connection = _index(cursor)

    index._create_bm25_index()

    assert cursor.executed[0] == (
        "SELECT pg_advisory_xact_lock(%s)",
        (_schema_lock_key("lex"),),
    )
    assert any("USING bm25(content)" in sql for sql, _ in cursor.executed)
    assert not any("USING GIN" in sql for sql, _ in cursor.executed)
    assert connection.commits == 1


@pytest.mark.parametrize("table_name", ["lex", "scene_lexical_v1"])
def test_bm25_search_applies_scope_ranking_limits_and_session_settings(table_name):
    cursor = FakeCursor(
        rows=[("m1", '{"uri":"ctx://acct/m1","level":0}', 1.25)]
    )
    index, connection = _index(cursor)
    index._table = table_name
    index._bm25_topk = 25
    index._bm25_k1 = 1.4
    index._bm25_b = 0.7
    index._bm25_taat = True

    hits = index.search(
        "database",
        10,
        {"account_id": "acct", "owner_space": "user:u1"},
    )

    setting_calls = [params for sql, params in cursor.executed if "set_config" in sql]
    assert len(setting_calls) == 1
    settings = list(zip(setting_calls[0][::2], setting_calls[0][1::2]))
    assert ("bm25_topk", "25") in settings
    assert ("bm25_k1", "1.4") in settings
    assert ("bm25_b", "0.7") in settings
    assert ("enable_bm25_taat", "on") in settings
    assert ("statement_timeout", "5000") in settings
    sql, params = cursor.executed[-1]
    assert f"indexscan (d idx_{table_name}_native_bm25)" in sql
    assert f"FROM {table_name}_docs d" in sql
    assert "ORDER BY d.content <&> %s DESC" in sql
    assert params == ("database", "acct", "user:u1", "database", 10)
    assert hits[0].score == 1.25
    assert hits[0].id == "m1"
    assert hits[0].metadata == {"uri": "ctx://acct/m1", "level": 0}
    assert connection.rollbacks == 1


def test_bm25_search_preserves_query_error_when_rollback_also_fails():
    class FailingCursor(FakeCursor):
        def execute(self, sql, params=None):
            super().execute(sql, params)
            if "ORDER BY" in sql:
                raise RuntimeError("original query error")

    index, connection = _index(FailingCursor())

    def fail_rollback():
        connection.rollbacks += 1
        raise RuntimeError("rollback error")

    connection.rollback = fail_rollback
    with pytest.raises(RuntimeError, match="original query error"):
        index.search("coffee", 5, {"account_id": "acct", "owner_space": "user:u1"})

    assert index._last_error == "RuntimeError"
    assert connection.rollbacks == 1
    assert connection.closes == 1


@pytest.mark.parametrize(
    "level, source_field, prefix_field",
    [
        (0, "abstract_digest", "l0_prefix_digest"),
        (1, "overview_digest", "overview_prefix_digest"),
        (2, "content_digest", "content_prefix_digest"),
    ],
)
def test_native_and_sqlite_share_bounded_evidence(tmp_path, level, source_field, prefix_field):
    prefix = "caf? trail"
    source = prefix + " mountain"
    score = {
        "_bm25_raw_score": 2.5,
        "_bm25_content_digest": "previous",
        "_bm25_projected_digest": "projected",
        "_bm25_scored_uri": "ctx://acct/previous",
    }
    metadata = {"node_created_at": "2026-01-01T00:00:00+00:00", **score}
    record = LexicalRecord(
        id="m1",
        uri="ctx://acct/m1",
        level=level,
        text=source,
        account_id="acct",
        owner_space="user:u1",
        metadata=metadata.copy(),
    )
    native, _ = _index(None)
    native._max_document_chars = len(prefix)
    native._document_truncations = 0
    prepared = native._prepare_record(record)
    assert prepared.content == prefix
    expected = {
        "node_created_at": metadata["node_created_at"],
        "uri": record.uri,
        "level": level,
        source_field: lexical_text_digest(source),
        prefix_field: lexical_text_digest(prefix),
        "text_digest": lexical_text_digest(prefix),
    }
    assert json.loads(prepared.metadata_json) == expected
    filters = {"account_id": record.account_id, "owner_space": record.owner_space}
    with closing(SQLiteLexicalIndex(str(tmp_path / "bounded.db"), max_document_chars=len(prefix))) as index:
        index.upsert_many([record])
        hit, = index.search("trail", 1, filters)
        assert hit.metadata == {**expected, **filters}
        assert index.replace_scopes(
            rebuild_id=index.begin_rebuild(),
            account_id=record.account_id,
            owner_spaces=[record.owner_space],
            records=[record],
        )
        rebuilt, = index.search("trail", 1, filters)
        assert rebuilt.metadata == hit.metadata
    assert record.metadata == metadata


def test_default_document_budget_covers_complete_field(tmp_path):
    record = LexicalRecord(
        id="m1",
        uri="ctx://acct/m1",
        level=2,
        text="trail".ljust(DEFAULT_MAX_DOCUMENT_CHARS),
        account_id="acct",
        owner_space="user:u1",
        metadata={},
    )
    with closing(SQLiteLexicalIndex(str(tmp_path / "default.db"))) as index:
        index.upsert_many([record])
        hit, = index.search("trail", 1, {"account_id": "acct"})
        assert hit.metadata["text_digest"] == lexical_text_digest(record.text)
        assert hit.metadata["content_digest"] == hit.metadata["text_digest"]


def test_rebuild_record_index_supports_staged_account_lookup():
    cursor = FakeCursor()
    index, connection = _index(cursor)
    index._max_document_chars = DEFAULT_MAX_DOCUMENT_CHARS
    cursor.one = (index._schema_version, index._schema_identity)
    index._create_schema(connection)
    ddl, = [
        sql for sql, _ in cursor.executed
        if sql.startswith("CREATE INDEX IF NOT EXISTS idx_lex_rebuild_record ")
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE lex_docs(account_id, record_id);
            CREATE TABLE lex_rebuild_docs(account_id, record_id, rebuild_id);
            INSERT INTO lex_docs VALUES ('acct', 'live');
            INSERT INTO lex_rebuild_docs VALUES ('other', 'staged', 'job');
        """)
        db.execute(ddl)
        assert db.execute("PRAGMA index_info(idx_lex_rebuild_record)").fetchall() == [(0, 1, "record_id")]
        index._record_accounts(cursor, ["live", "staged"])
        query, args = cursor.executed[-1]
        assert db.execute(query.replace("%s", "?"), args).fetchall() == [("acct",), ("other",)]


@pytest.mark.parametrize("operation", ["delete", "retry", "inferred_account"])
def test_delete_keeps_other_account_rebuild_current(tmp_path, operation):
    owner = "user:u1"
    filters = {"account_id": "acct", "owner_space": owner}
    record = IndexRecord("m1", "ctx://acct/m1", 0, "trail", filters, {})
    other = LexicalRecord("m2", "ctx://other/m2", 0, "forest", "other", owner, {})
    with closing(SQLiteLexicalIndex(str(tmp_path / "accounts.db"))) as index:
        writer = CompositeProjectionWriter(None, index)
        index.upsert_many([other])
        writer.upsert([record])
        if operation == "retry":
            writer.delete(["m1"], account_id="acct")
        rebuild_id = index.begin_rebuild()
        if operation == "inferred_account":
            index.delete(["m1"])
        else:
            writer.delete(["m1", "m2"], account_id="acct")
        hit, = index.search("forest", 1, {"account_id": "other"})
        assert hit.id == other.id
        assert index.health()["records"] == 1
        assert index.replace_scopes(
            rebuild_id=rebuild_id, account_id="other", owner_spaces=[owner], records=[other],
        )
        assert index.ready_scopes("other", [owner]) == {owner}
        rebuilt, = index.search("forest", 1, {"account_id": "other"})
        assert rebuilt.metadata == hit.metadata
