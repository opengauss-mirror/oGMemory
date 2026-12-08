"""Real SQL initialization and HTTP extraction against a pre-existing raw node."""

import os
from uuid import UUID, uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import parse_dsn

import server.app as app_module
from core.graph_enums import RawDataType
from core.models import RequestContext
from fs.sql_adapter.pool import SharedConnectionPool, pooled_sql_transaction
from providers.graph_store import SQLGraphStore
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService
from service.graph_service import GraphService
from tests.integration.test_graph_space_tenant_runtime import tenant_database

pytestmark = pytest.mark.integration


def _run_operator_request(memory, config, store, ctx, monkeypatch):
    raw = GraphService(store).create_raw_node(RawDataType.IMAGE, "sample-image", ctx)
    monkeypatch.setattr(app_module, "_service", memory)
    monkeypatch.setattr(app_module, "_operator_service", None)
    monkeypatch.setattr(app_module, "get_config", lambda: config)
    monkeypatch.setattr(app_module, "_build_authenticated_context", lambda params: ctx)

    endpoint = "/api/v1/operators/image_caption/run"
    payload = {"raw_node_id": raw.node_id}
    with app_module.app.test_client() as client:
        response = client.post(endpoint, json=payload)
    result = response.get_json()
    print({"request": f"POST {endpoint}", "body": payload, "status": response.status_code, "result": result})
    assert response.status_code == 200 and result["ok"] is True
    persisted = store.get_node(result["extracted_node_id"], ctx)
    assert UUID(persisted.source_raw_id) == UUID(raw.node_id)
    assert persisted.extracted_content == result["extracted_content"]
    assert app_module._operator_service._graph._store._shared_pool is memory._get_shared_sql_pool()


def test_operator_initialization_reads_and_persists_sql_graph(monkeypatch):
    dsn = os.environ.get("OGMEM_TEST_DSN")
    if not dsn:
        pytest.skip("Set OGMEM_TEST_DSN to an isolated PostgreSQL database")
    ctx = RequestContext(
        account_id=f"operator-init-{uuid4()}", user_id="u", agent_id="a",
        session_id="s", trace_id="t",
    )
    config = OgMemConfig(storage_backend="sql", sql_connection_string=dsn, sql_pool_size=2)
    memory = MemoryService(config=config, defer_start=True)
    pool = memory._get_shared_sql_pool()
    store = SQLGraphStore(pool=pool)
    try:
        _run_operator_request(memory, config, store, ctx, monkeypatch)
    finally:
        with pooled_sql_transaction(pool.get_connection, pool.return_connection, pool.discard_connection) as conn:
            store.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute("DELETE FROM graph_nodes WHERE account_id = %s", (ctx.account_id,))
        pool.close_all()


def test_operator_http_reuses_open_gauss_pool(tenant_database, monkeypatch, tmp_path):
    pool, _, ctx = tenant_database
    config_file = tmp_path / "operator.yaml"
    config_file.write_text("storage:\n  backend: sql\n  dialect: opengauss\n")
    monkeypatch.setenv("STORAGE_DB_CONNECTION_STRING", pool.connection_string)
    monkeypatch.setenv("STORAGE_SCHEMA_CONNECTION_STRING", pool._schema_connection_string)
    config = OgMemConfig.load(str(config_file))
    memory = MemoryService(config=config, defer_start=True)
    try:
        _run_operator_request(memory, config, SQLGraphStore(pool=pool), ctx, monkeypatch)
    finally:
        if memory._sql_pool is not None:
            memory._sql_pool.close_all()


def test_graph_upgrade_keeps_node_after_schema_ownership_transfer(tenant_database):
    admin_dsn = os.environ.get("TEST_TENANT_ADMIN_DSN")
    if not admin_dsn:
        pytest.skip("The graph ownership transfer uses an isolated database administrator")
    pool, _, ctx = tenant_database
    runtime = parse_dsn(pool.connection_string)
    runtime_role = sql.Identifier(runtime["user"])
    with pool.schema_connection() as conn, conn, conn.cursor() as cur:
        cur.execute("SELECT current_schema(), current_user")
        schema, owner = cur.fetchone()
        cur.execute(sql.SQL("GRANT CREATE ON SCHEMA {} TO {}").format(sql.Identifier(schema), runtime_role))

    old_pool = SharedConnectionPool(pool.connection_string, dialect=pool.dialect)
    try:
        old_graph = GraphService(SQLGraphStore(pool=old_pool))
        raw = old_graph.create_raw_node(RawDataType.IMAGE, "existing input", ctx)
    finally:
        old_pool.close_all()

    with psycopg2.connect(admin_dsn, dbname=runtime["dbname"]) as admin, admin.cursor() as cur:
        for table in ("graph_nodes", "graph_edges"):
            cur.execute(sql.SQL("ALTER TABLE {} OWNER TO {}").format(
                sql.Identifier(schema, table), sql.Identifier(owner)))
        for name, signature in (
            ("update_graph_node_timestamp", ""),
            ("calculate_pagerank_incremental", "uuid, double precision, integer"),
            ("get_node_neighbors", "uuid, text[]"),
            ("get_supporting_chain", "uuid"),
            ("graph_edge_endpoints_visible", "text, uuid, uuid"),
        ):
            cur.execute(sql.SQL("ALTER FUNCTION {}({}) OWNER TO {}").format(
                sql.Identifier(schema, name), sql.SQL(signature), sql.Identifier(owner)))
        cur.execute(sql.SQL("REVOKE CREATE ON SCHEMA {} FROM {}").format(sql.Identifier(schema), runtime_role))

    graph = SQLGraphStore(pool=pool)
    recovered = graph.get_node(raw.node_id, ctx)
    assert recovered is not None
    assert recovered.content == raw.content
