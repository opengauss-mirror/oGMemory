"""Unit tests for SQLRelationStore."""

import json
from unittest.mock import MagicMock, patch

import pytest

from core.errors import AccessDeniedError
from core.models import RelationEdge, RequestContext


def _ctx(account_id="test-account"):
    return RequestContext(
        account_id=account_id,
        user_id="user-123",
        agent_id="agent-456",
        session_id="session-789",
        trace_id="trace-abc",
    )


@pytest.fixture
def mock_store():
    """Create SQLRelationStore with mocked psycopg2 connection pool."""
    with patch("providers.relation_store.sql_relation_store.psycopg2") as mock_pg, \
         patch("providers.relation_store.sql_relation_store._HAS_PSYCOPG2", True):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = lambda s: mock_cursor
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_pg.connect.return_value = mock_conn

        from providers.relation_store.sql_relation_store import SQLRelationStore

        store = SQLRelationStore.__new__(SQLRelationStore)
        store._connection_string = "host=localhost dbname=test"
        store._pool_size = 5
        store._pool = []
        store._get_connection = lambda: mock_conn
        store._return_connection = lambda c: None

        yield store, mock_conn, mock_cursor


class TestGetEdges:

    def test_returns_edges(self, mock_store):
        store, conn, cursor = mock_store
        ctx = _ctx()
        cursor.fetchall.return_value = [
            (
                "ctx://test-account/users/user-123/memories/profile",
                "ctx://test-account/users/user-123/memories/entities/coffee",
                "related_to",
                0.9,
                "test",
            )
        ]

        edges = store.get_edges(
            "ctx://test-account/users/user-123/memories/profile",
            ctx,
        )

        assert len(edges) == 1
        assert edges[0].relation_type == "related_to"
        assert edges[0].weight == 0.9

    def test_filters_by_account_id(self, mock_store):
        store, conn, cursor = mock_store
        ctx = _ctx()

        store.get_edges("ctx://test-account/users/user-123/memories/profile", ctx)

        sql = cursor.execute.call_args.args[0]
        params = cursor.execute.call_args.args[1]
        assert "account_id = %s" in sql
        assert params == (
            "ctx://test-account/users/user-123/memories/profile",
            "test-account",
        )

    def test_cross_account_denied(self, mock_store):
        store, conn, cursor = mock_store

        with pytest.raises(AccessDeniedError, match="belongs to account"):
            store.get_edges(
                "ctx://other-account/users/alice/memories/profile",
                _ctx(),
            )


class TestUpsertEdges:

    def test_uses_request_context_account(self, mock_store):
        store, conn, cursor = mock_store
        ctx = _ctx()
        edges = [
            RelationEdge(
                from_uri="ctx://test-account/users/user-123/memories/profile",
                to_uri="ctx://test-account/users/user-123/memories/entities/coffee",
                relation_type="related_to",
                weight=0.8,
                reason="test",
            )
        ]

        store.upsert_edges(edges, ctx)

        params = cursor.execute.call_args.args[1]
        assert params[-1] == "test-account"
        conn.commit.assert_called_once()

    def test_cross_account_denied(self, mock_store):
        store, conn, cursor = mock_store
        edges = [
            RelationEdge(
                from_uri="ctx://other-account/users/alice/memories/profile",
                to_uri="ctx://other-account/users/alice/memories/entities/coffee",
                relation_type="related_to",
                weight=0.8,
                reason="cross-account",
            )
        ]

        with pytest.raises(AccessDeniedError, match="belongs to account"):
            store.upsert_edges(edges, _ctx())

    def test_validates_all_edge_sources(self, mock_store):
        store, conn, cursor = mock_store
        edges = [
            RelationEdge(
                from_uri="ctx://test-account/users/user-123/memories/profile",
                to_uri="ctx://test-account/users/user-123/memories/entities/coffee",
                relation_type="related_to",
                weight=0.8,
                reason="ok",
            ),
            RelationEdge(
                from_uri="ctx://other-account/users/alice/memories/profile",
                to_uri="ctx://other-account/users/alice/memories/entities/tea",
                relation_type="related_to",
                weight=0.7,
                reason="bad",
            ),
        ]

        with pytest.raises(AccessDeniedError, match="belongs to account"):
            store.upsert_edges(edges, _ctx())


class TestGetOneHop:

    def test_filters_by_account_id_and_limit(self, mock_store):
        store, conn, cursor = mock_store
        ctx = _ctx()
        cursor.fetchall.return_value = [
            (
                "ctx://test-account/users/user-123/memories/profile",
                "ctx://test-account/users/user-123/memories/entities/entity1",
                "related_to",
                0.95,
                "highest",
            ),
            (
                "ctx://test-account/users/user-123/memories/profile",
                "ctx://test-account/users/user-123/memories/entities/entity2",
                "related_to",
                0.85,
                "second",
            ),
        ]

        edges = store.get_one_hop(
            "ctx://test-account/users/user-123/memories/profile",
            ctx,
            limit=2,
        )

        sql = cursor.execute.call_args.args[0]
        params = cursor.execute.call_args.args[1]
        assert "account_id = %s" in sql
        assert (*params[:2], params[-1]) == (
            "ctx://test-account/users/user-123/memories/profile",
            "test-account",
            2,
        )
        assert [edge.weight for edge in edges] == [0.95, 0.85]

    def test_cross_account_denied(self, mock_store):
        store, conn, cursor = mock_store

        with pytest.raises(AccessDeniedError, match="belongs to account"):
            store.get_one_hop(
                "ctx://other-account/users/alice/memories/profile",
                _ctx(),
                limit=1,
            )


class TestConstructor:

    def test_raises_without_psycopg2(self):
        with patch("providers.relation_store.sql_relation_store._HAS_PSYCOPG2", False):
            from providers.relation_store.sql_relation_store import SQLRelationStore

            with pytest.raises(ImportError, match="psycopg2 is required"):
                SQLRelationStore("host=localhost")


class TestFallbackToContextNodes:
    """Tests for fallback logic when relation_edges table is empty."""

    def test_get_edges_fallback_when_relation_edges_empty(self, mock_store):
        """get_edges should fallback to context_nodes.relations when relation_edges has no data."""
        store, conn, cursor = mock_store
        ctx = _ctx()

        # First query: relation_edges returns empty
        cursor.fetchall.return_value = []

        # Mock _fallback_from_context_nodes to return relations
        relations_json = [
            {
                "from_uri": "ctx://test-account/users/user-123/memories/profile",
                "to_uri": "ctx://test-account/users/user-123/memories/entities/coffee",
                "relation_type": "related_to",
                "weight": 0.85,
                "reason": "fallback test",
            },
            {
                "from_uri": "ctx://test-account/users/user-123/memories/profile",
                "to_uri": "ctx://test-account/users/user-123/memories/entities/tea",
                "relation_type": "related_to",
                "weight": 0.75,
                "reason": "fallback test 2",
            },
        ]

        with patch.object(store, '_fallback_from_context_nodes', return_value=[
            RelationEdge(
                from_uri=r["from_uri"],
                to_uri=r["to_uri"],
                relation_type=r["relation_type"],
                weight=r["weight"],
                reason=r["reason"],
            )
            for r in relations_json
        ]):
            edges = store.get_edges(
                "ctx://test-account/users/user-123/memories/profile",
                ctx,
            )

        assert len(edges) == 2
        assert edges[0].to_uri.endswith("coffee")
        assert edges[0].weight == 0.85

    def test_get_edges_prefers_relation_edges_when_has_data(self, mock_store):
        """get_edges should use relation_edges data when available, not fallback."""
        store, conn, cursor = mock_store
        ctx = _ctx()

        # relation_edges returns data
        cursor.fetchall.return_value = [
            (
                "ctx://test-account/users/user-123/memories/profile",
                "ctx://test-account/users/user-123/memories/entities/coffee",
                "related_to",
                0.95,
                "from relation_edges",
            )
        ]

        # Mock fallback (should NOT be called)
        with patch.object(store, '_fallback_from_context_nodes', return_value=[
            RelationEdge(
                from_uri="ctx://test-account/users/user-123/memories/profile",
                to_uri="ctx://test-account/users/user-123/memories/entities/fallback",
                relation_type="related_to",
                weight=0.5,
                reason="should not appear",
            )
        ]):
            edges = store.get_edges(
                "ctx://test-account/users/user-123/memories/profile",
                ctx,
            )

        assert len(edges) == 1
        assert edges[0].reason == "from relation_edges"
        assert edges[0].weight == 0.95

    def test_get_one_hop_fallback_and_sorts_by_weight(self, relation_db):
        """get_one_hop should fallback to context_nodes and sort by weight."""
        store, _, db, _ = relation_db
        ctx = _ctx()
        from dataclasses import asdict

        fallback_edges = [
            RelationEdge(
                from_uri="ctx://test-account/users/user-123/memories/profile",
                to_uri="ctx://test-account/users/user-123/memories/entities/low",
                relation_type="related_to",
                weight=0.5,
                reason="lowest weight",
            ),
            RelationEdge(
                from_uri="ctx://test-account/users/user-123/memories/profile",
                to_uri="ctx://test-account/users/user-123/memories/entities/high",
                relation_type="related_to",
                weight=0.95,
                reason="highest weight",
            ),
            RelationEdge(
                from_uri="ctx://test-account/users/user-123/memories/profile",
                to_uri="ctx://test-account/users/user-123/memories/entities/mid",
                relation_type="related_to",
                weight=0.75,
                reason="middle weight",
            ),
        ]

        source = fallback_edges[0].from_uri
        db.execute("INSERT INTO context_nodes(account_id,uri,relations) VALUES (?,?,?)",
                   (ctx.account_id, source, json.dumps([asdict(e) for e in fallback_edges])))
        db.executemany("INSERT INTO context_nodes(account_id,uri,status) VALUES (?,?,'ACTIVE')",
                       [(ctx.account_id, e.to_uri) for e in fallback_edges])
        edges = store.get_one_hop(source, ctx, limit=2)

        # Should be sorted by weight DESC and limited to 2
        assert len(edges) == 2
        assert edges[0].weight == 0.95
        assert edges[1].weight == 0.75

    def test_one_hop_orders_distinct_legacy_edges_before_limit(self, relation_db):
        store, _, db, _ = relation_db
        src, a, b = [f"ctx://test-account/users/user-123/memories/{name}" for name in ("src", "a", "b")]
        raw = json.dumps([
            dict(from_uri=src, to_uri=dst, relation_type=kind, weight=weight, reason="")
            for dst, kind, weight in [(b, "z", .9), (b, "z", 1.), (b, "a", .8), (a, "z", .8), (a, "a", .8)]
        ])
        db.executemany("INSERT INTO context_nodes(account_id,uri,status,relations) VALUES (?,?, 'ACTIVE',?)",
                       [(_ctx().account_id, u, raw if u == src else None) for u in (src, a, b)])

        edges = store.get_one_hop(src, _ctx(), limit=3)
        assert [(e.to_uri, e.relation_type, e.weight) for e in edges] == [
            (b, "z", 1.), (a, "a", .8), (a, "z", .8),
        ]

    def test_get_one_hop_prefers_relation_edges_when_has_data(self, mock_store):
        """get_one_hop should use relation_edges when available, not fallback."""
        store, conn, cursor = mock_store
        ctx = _ctx()

        # relation_edges returns sorted data
        cursor.fetchall.return_value = [
            (
                "ctx://test-account/users/user-123/memories/profile",
                "ctx://test-account/users/user-123/memories/entities/top",
                "related_to",
                0.99,
                "from relation_edges",
            )
        ]

        with patch.object(store, '_fallback_from_context_nodes', return_value=[
            RelationEdge(
                from_uri="ctx://test-account/users/user-123/memories/profile",
                to_uri="ctx://test-account/users/user-123/memories/entities/fallback",
                relation_type="related_to",
                weight=0.5,
                reason="should not appear",
            )
        ]):
            edges = store.get_one_hop(
                "ctx://test-account/users/user-123/memories/profile",
                ctx,
                limit=1,
            )

        assert len(edges) == 1
        assert edges[0].reason == "from relation_edges"

    def test_fallback_from_context_nodes_parses_json(self, mock_store):
        """_fallback_from_context_nodes should parse relations JSON correctly."""
        store, conn, cursor = mock_store
        ctx = _ctx()

        # Mock context_nodes.relations column with JSON
        relations_json = '[{"from_uri": "uri1", "to_uri": "uri2", "relation_type": "test", "weight": 0.8, "reason": "ok"}]'
        cursor.fetchone.return_value = (relations_json,)

        edges = store._fallback_from_context_nodes(
            "ctx://test-account/users/user-123/memories/profile",
            ctx,
        )

        assert len(edges) == 1
        assert edges[0].from_uri == "uri1"
        assert edges[0].to_uri == "uri2"
        assert edges[0].weight == 0.8

    def test_fallback_from_context_nodes_returns_empty_when_node_missing(self, mock_store):
        """_fallback_from_context_nodes should return empty list when node doesn't exist."""
        store, conn, cursor = mock_store
        ctx = _ctx()

        cursor.fetchone.return_value = None

        edges = store._fallback_from_context_nodes(
            "ctx://test-account/users/user-123/memories/profile",
            ctx,
        )

        assert edges == []


class TestRegressionRelationWriteRead:
    """Regression: verify relations written to context_nodes can be read via get_one_hop.

    This tests the scenario where:
    1. ContextNode is written with _relations metadata (stored in context_nodes.relations)
    2. relation_edges table is empty (write path hasn't synced)
    3. ResultRanker calls SQLRelationStore.get_one_hop()
    4. Relations are correctly returned via fallback
    """

    def test_write_node_with_relations_read_via_get_one_hop(self, mock_store):
        """Regression: relations in context_nodes.relations should be readable."""
        store, conn, cursor = mock_store
        ctx = _ctx()

        # Simulate: context_nodes.relations has JSON data (from write_node)
        relations_json = json.dumps([
            {
                "from_uri": "ctx://test-account/users/user-123/memories/profile",
                "to_uri": "ctx://test-account/users/user-123/memories/entities/coffee",
                "relation_type": "related_to",
                "weight": 0.85,
                "reason": "user preference",
            },
            {
                "from_uri": "ctx://test-account/users/user-123/memories/profile",
                "to_uri": "ctx://test-account/users/user-123/memories/entities/tea",
                "relation_type": "related_to",
                "weight": 0.75,
                "reason": "secondary preference",
            },
        ])

        cursor.fetchall.side_effect = [[], [tuple(r.values()) for r in json.loads(relations_json)]]

        # ResultRanker calls get_one_hop
        edges = store.get_one_hop(
            "ctx://test-account/users/user-123/memories/profile",
            ctx,
            limit=3,
        )

        assert len(edges) == 2
        # Should be sorted by weight DESC
        assert edges[0].weight == 0.85
        assert edges[0].to_uri.endswith("coffee")
        assert edges[1].weight == 0.75
        assert edges[1].to_uri.endswith("tea")

    def test_multiple_nodes_with_cross_references(self, mock_store):
        """Regression: multiple nodes with different relations all readable."""
        store, conn, cursor = mock_store
        ctx = _ctx()

        # First node: profile with relations
        profile_relations = json.dumps([
            {
                "from_uri": "ctx://test-account/users/user-123/memories/profile",
                "to_uri": "ctx://test-account/users/user-123/memories/preferences/coffee",
                "relation_type": "has_preference",
                "weight": 0.9,
                "reason": "main preference",
            },
        ])

        cursor.fetchall.side_effect = [[], [tuple(r.values()) for r in json.loads(profile_relations)]]
        edges = store.get_one_hop(
            "ctx://test-account/users/user-123/memories/profile",
            ctx,
        )
        assert len(edges) == 1
        assert edges[0].relation_type == "has_preference"


class TestOwnerSpaceAccess:
    """Security tests: owner_space isolation for get_edges / upsert / fallback."""

    def test_own_user_space_allowed(self, mock_store):
        store, conn, cursor = mock_store
        ctx = RequestContext(
            account_id="acme", user_id="u1", agent_id="",
            session_id="s1", trace_id="t1",
        )
        cursor.fetchall.return_value = []
        cursor.fetchone.return_value = None

        # Own user space — should not raise
        store.get_edges("ctx://acme/users/u1/memories/profile", ctx)

    def test_other_user_denied(self, mock_store):
        store, conn, cursor = mock_store
        ctx = RequestContext(
            account_id="acme", user_id="u1", agent_id="",
            session_id="s1", trace_id="t1",
        )

        with pytest.raises(AccessDeniedError, match="owner_space"):
            store.get_edges("ctx://acme/users/u2/memories/profile", ctx)

    def test_visible_agent_space_allowed(self, mock_store):
        store, conn, cursor = mock_store
        ctx = RequestContext(
            account_id="acme", user_id="u1", agent_id="",
            session_id="s1", trace_id="t1",
            visible_owner_spaces=("user:u1", "agent:shared-bot"),
        )
        cursor.fetchall.return_value = []

        with patch.object(store, '_fallback_from_context_nodes', return_value=[]):
            edges = store.get_edges(
                "ctx://acme/agents/shared-bot/memories/profile", ctx,
            )
        assert edges == []

    def test_non_visible_agent_space_denied(self, mock_store):
        store, conn, cursor = mock_store
        ctx = RequestContext(
            account_id="acme", user_id="u1", agent_id="",
            session_id="s1", trace_id="t1",
            visible_owner_spaces=("user:u1",),
        )

        with pytest.raises(AccessDeniedError, match="owner_space"):
            store.get_edges(
                "ctx://acme/agents/secret-bot/memories/profile", ctx,
            )

    def test_session_uri_no_owner_allowed(self, mock_store):
        store, conn, cursor = mock_store
        ctx = RequestContext(
            account_id="acme", user_id="u1", agent_id="",
            session_id="s1", trace_id="t1",
        )
        cursor.fetchall.return_value = []

        with patch.object(store, '_fallback_from_context_nodes', return_value=[]):
            edges = store.get_edges(
                "ctx://acme/sessions/s1/history/archive1", ctx,
            )
        assert edges == []

    def test_upsert_other_user_denied(self, mock_store):
        store, conn, cursor = mock_store
        ctx = RequestContext(
            account_id="acme", user_id="u1", agent_id="",
            session_id="s1", trace_id="t1",
        )
        edges = [
            RelationEdge(
                from_uri="ctx://acme/users/u2/memories/profile",
                to_uri="ctx://acme/users/u2/memories/entities/x",
                relation_type="related_to",
                weight=0.8,
                reason="attack",
            )
        ]

        with pytest.raises(AccessDeniedError, match="owner_space"):
            store.upsert_edges(edges, ctx)

    def test_fallback_denies_other_user(self, mock_store):
        """Fallback path also enforces owner_space — other user cannot read."""
        store, conn, cursor = mock_store
        ctx = RequestContext(
            account_id="acme", user_id="u1", agent_id="",
            session_id="s1", trace_id="t1",
        )

        with pytest.raises(AccessDeniedError, match="owner_space"):
            store._fallback_from_context_nodes(
                "ctx://acme/users/u2/memories/profile", ctx,
            )

    def test_fallback_logs_warning(self, mock_store, caplog):
        """Fallback path should log a warning when triggered."""
        import logging
        store, conn, cursor = mock_store
        ctx = RequestContext(
            account_id="acme", user_id="u1", agent_id="",
            session_id="s1", trace_id="t1",
        )
        cursor.fetchone.return_value = None

        with caplog.at_level(logging.WARNING, logger="providers.relation_store.sql_relation_store"):
            store._fallback_from_context_nodes(
                "ctx://acme/users/u1/memories/profile", ctx,
            )

        assert any("falling back" in r.message for r in caplog.records)


class TestRegressionMoveNodeURIUpdate:
    """Regression: verify relations are updated after move_node.

    This tests the scenario where:
    1. Node has relations stored in context_nodes.relations
    2. Node is moved via move_node() to a new URI
    3. relation_edges should be updated with new URI
    4. Old URI should no longer appear in relations
    """

    def test_move_node_updates_relation_uri_in_edges(self, mock_store):
        """Regression: move_node cascades to relation_edges URI updates."""
        store, conn, cursor = mock_store
        ctx = _ctx()

        old_uri = "ctx://test-account/users/user-123/memories/preferences/coffee"
        new_uri = "ctx://test-account/users/user-123/memories/preferences/latte"

        # After move, relation_edges should have new URI, not old
        # Simulate: relation_edges has updated data
        cursor.fetchall.return_value = [
            (
                new_uri,  # from_uri updated
                "ctx://test-account/users/user-123/memories/entities/milk",
                "related_to",
                0.8,
                "after move",
            ),
        ]

        # Query with new URI should return updated relation
        edges = store.get_edges(new_uri, ctx)
        assert len(edges) == 1
        assert edges[0].from_uri == new_uri
        assert edges[0].reason == "after move"

    def test_old_uri_no_relations_after_move(self, mock_store):
        """Regression: old URI should have no relations after move."""
        store, conn, cursor = mock_store
        ctx = _ctx()

        old_uri = "ctx://test-account/users/user-123/memories/preferences/coffee"

        # relation_edges has no data for old URI
        cursor.fetchall.return_value = []

        # context_nodes also has no data for old URI (moved)
        cursor.fetchone.return_value = None

        # Query with old URI should return empty
        edges = store.get_edges(old_uri, ctx)
        assert edges == []

    def test_fallback_reads_correct_uri_after_move(self, mock_store):
        """Regression: fallback reads from context_nodes with correct (new) URI."""
        store, conn, cursor = mock_store
        ctx = _ctx()

        new_uri = "ctx://test-account/users/user-123/memories/preferences/latte"

        # context_nodes has relation with updated URI
        relations_json = json.dumps([
            {
                "from_uri": new_uri,  # updated URI
                "to_uri": "ctx://test-account/users/user-123/memories/entities/milk",
                "relation_type": "related_to",
                "weight": 0.9,
                "reason": "post-move relation",
            },
        ])
        cursor.fetchall.side_effect = [[], [tuple(r.values()) for r in json.loads(relations_json)]]

        edges = store.get_one_hop(new_uri, ctx)
        assert len(edges) == 1
        assert edges[0].from_uri == new_uri
        assert "coffee" not in edges[0].from_uri  # old URI should not appear


def test_batch_neighbors_preserve_each_anchor_and_revision(mock_store):
    store, _, cursor = mock_store
    ctx = _ctx()
    a, b, target = [f"ctx://test-account/users/user-123/memories/entities/{i}" for i in range(3)]
    cursor.fetchall.return_value = [
        (a, target, "A", "", "entity", "related_to", 0.8, "", None, 4, 9),
        (b, target, "B", "", "entity", "related_to", 0.7, "", None, 5, 9),
    ]
    grouped = store.get_relation_neighbors_many([a, b, a], ctx, limit=1)
    assert {key: [(v.uri, v.source_revision, v.target_revision) for v in values]
            for key, values in grouped.items()} == {a: [(target, 4, 9)], b: [(target, 5, 9)]}
    sql, params = cursor.execute.call_args.args
    assert "PARTITION BY re.from_uri ORDER BY re.weight DESC" in sql
    assert (*params[:3], params[-1]) == (ctx.account_id, [a, b], 0.0, 1)


@pytest.fixture
def relation_db(mock_store):
    import sqlite3
    from contextlib import closing

    store, _, cursor = mock_store
    store._sql_dialect = "mysql"
    store.bind_context = MagicMock()
    database = f"file:relations-{id(store)}?mode=memory&cache=shared"
    with closing(sqlite3.connect(database, uri=True)) as db, closing(sqlite3.connect(database, uri=True)) as writer:
        db.execute("CREATE TABLE context_nodes(account_id, uri, status, relations, version DEFAULT 1, "
                   "abstract, overview, category)")
        db.execute("CREATE TABLE relation_edges(account_id, from_uri, to_uri, relation_type, weight, "
                   "reason, edge_projection)")
        import re
        db.create_function("regexp_like", 3, lambda uri, pattern, flags: bool(re.search(pattern, uri)))
        rows = db.cursor()

        def execute(sql, args):
            fields = ", ".join(f"json_extract(j.value, '$.{k}') AS {k}" for k in
                               ("from_uri", "to_uri", "relation_type", "weight", "reason"))
            sql = re.sub(r"JSON_TABLE.*?\)\) j", "json_each(n.relations) j", sql.replace("j.*", fields))
            return rows.execute(sql.replace("%s", "?"), args)

        cursor.execute.side_effect = execute
        cursor.fetchall.side_effect = rows.fetchall
        cursor.fetchone.side_effect = rows.fetchone
        yield store, cursor, db, writer


@pytest.mark.parametrize("batch", [True, False])
@pytest.mark.parametrize("promote", [True, False])
def test_neighbor_snapshot_during_reweight(relation_db, batch, promote):
    store, cursor, db, writer = relation_db
    ctx = _ctx()
    source, live, hidden = [f"ctx://test-account/users/user-123/memories/entities/{i}" for i in range(3)]
    hidden = hidden.replace("user-123", "user-456")
    db.executemany("INSERT INTO context_nodes(account_id,uri,status) VALUES (?,?,'ACTIVE')",
                   [(ctx.account_id, uri) for uri in (source, live, hidden)])
    db.executemany("INSERT INTO relation_edges VALUES (?, ?, ?, 'related', ?, '', NULL)",
                   [(ctx.account_id, source, hidden, .9), (ctx.account_id, source, live, .8)])
    db.commit()
    fetch = cursor.fetchall.side_effect

    def fetch_then_reweight():
        rows = fetch()
        with writer:
            writer.execute("UPDATE relation_edges SET weight = ? WHERE to_uri = ?",
                           (1., live) if promote else (.7, hidden))
        return rows

    cursor.fetchall.side_effect = fetch_then_reweight
    if batch:
        groups = store.get_relation_neighbors_many([source, live], ctx, limit=1)
        assert [(edge.uri, edge.weight) for edge in groups[source]] == [(live, .8)]
    else:
        assert [(e.to_uri, e.weight) for e in store.get_one_hop(source, ctx, limit=1)] == [(live, .8)]
    cursor.fetchall.assert_called_once()


@pytest.mark.parametrize("owner, status", [("user-123", "ARCHIVED"), ("user-456", "ACTIVE")])
def test_readable_active_targets_before_limit_including_legacy_relations(relation_db, owner, status):
    store, _, db, _ = relation_db
    ctx = _ctx()
    a, old, live = [f"ctx://test-account/users/user-123/memories/entities/{i}" for i in range(3)]
    old = old.replace("user-123", owner)
    edges = [dict(from_uri=a, to_uri=u, relation_type="related", weight=w, reason="")
             for u, w in [(old, 1.), (live, .5)]]
    db.executemany("INSERT INTO context_nodes(account_id,uri,status,relations) VALUES (?,?,?,?)", [
        (ctx.account_id, a, "ACTIVE", json.dumps(edges)), (ctx.account_id, live, "ACTIVE", None),
        (ctx.account_id, old, status, None), ("other", old, "ACTIVE", None)])
    db.executemany("INSERT INTO relation_edges VALUES (?, ?, ?, 'related', ?, '', NULL)",
                   [(ctx.account_id, a, e["to_uri"], e["weight"]) for e in edges])
    assert {edge.to_uri for edge in store.get_edges(a, ctx)} == {old, live}
    assert store.get_relation_neighbors(a, ctx, limit=1)[0].uri == live
    assert store.get_relation_neighbors_many([a, live], ctx, limit=1)[a][0].uri == live
    assert store.get_one_hop(a, ctx, limit=1)[0].to_uri == live
    db.execute("DELETE FROM relation_edges")
    assert store.get_one_hop(a, ctx, limit=1)[0].to_uri == live


def _assert_read_committed_binding(cursor, ctx):
    from core.tenant_scope import DBTenantScope, account_fence_key

    expected = [(f"SET LOCAL {name} = %s", (value,))
                for name, value in DBTenantScope.from_context(ctx).settings()]
    expected.append(("SELECT pg_advisory_xact_lock_shared(%s)", (account_fence_key(ctx.account_id),)))
    assert [call.args for call in cursor.execute.call_args_list[:len(expected)]] == expected


@pytest.mark.parametrize("batch", [True, False])
def test_neighbor_snapshot_after_tenant_lock(mock_store, batch):
    store, conn, cursor = mock_store
    conn.get_transaction_status.return_value = 0
    source, target = [f"ctx://test-account/users/user-123/memories/entities/{i}" for i in range(2)]
    ctx = _ctx()
    if batch:
        cursor.fetchall.return_value = [(source, target, "", "", "entity", "related", 1., "", None, 1, 1)]
        assert store.get_relation_neighbors_many([source], ctx)[source][0].uri == target
    else:
        cursor.fetchall.return_value = [(source, target, "related", 1., "")]
        assert store.get_one_hop(source, ctx)[0].to_uri == target
    _assert_read_committed_binding(cursor, ctx)


def test_neighbor_acl_checks_seeds_and_targets(mock_store):
    store, _, cursor = mock_store
    a, b = [f"ctx://test-account/users/user-123/memories/entities/{i}" for i in range(2)]
    cursor.fetchall.return_value = [(a, b, "", "", "entity", "related", 1., "", None, 1, 1)]
    from fs.access_control import check_uri_access

    with patch("providers.relation_store.sql_relation_store.check_uri_access", wraps=check_uri_access) as check:
        assert store.get_relation_neighbors(a, _ctx())[0].uri == b
        assert [call.args[1]["slug"] for call in check.call_args_list] == ["0", "1"]
