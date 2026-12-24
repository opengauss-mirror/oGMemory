"""Default-A upgrade, backlog replay and cold service restart on an isolated schema."""

import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extras import Json

from core.models import ContextNode, IndexRecord, RequestContext
from core.tenant_scope import DBTenantScope, tenant_scope
from index.outbox_worker import create_upsert_event
from providers.embedder.mock_embedder import MockEmbedder
from providers.unified_config import OgMemConfig
from providers.vector_index.opengauss_index import OpenGaussVectorIndex
from server.memory_service import MemoryService
from server.sql_control_plane_store import SQLControlPlaneStore
from session.sql_archive_store import SQLSessionArchiveStore

pytestmark = pytest.mark.integration

CTX = RequestContext("upgrade", "reader", "agent", "session", "trace")
URI = "ctx://upgrade/users/reader/memories/profile"
BODY = "Keep tea leaves in a sealed tin."
FILTERS = {"account_id": CTX.account_id, "owner_space": "user:reader"}


def seed(conn):
    fixture = Path(__file__).parents[1] / "fixtures/sql/pre_default_a.sql"
    record = IndexRecord(IndexRecord.generate_id(URI + "/content.md", 2), URI + "/content.md",
                         2, BODY, FILTERS, {"node_uri": URI})
    event = create_upsert_event(URI, [record])
    with conn, conn.cursor() as cur:
        cur.execute(fixture.read_text())
        cur.execute("INSERT INTO cp_accounts(account_id) VALUES ('upgrade')")
        cur.execute("INSERT INTO cp_users(account_id,user_id,key) VALUES ('upgrade','reader','old-key')")
        cur.execute("INSERT INTO context_nodes(uri,account_id,owner_space,category,context_type,"
                    "abstract,overview,content) VALUES (%s,'upgrade','user:reader','profile','MEMORY',%s,%s,%s)",
                    (URI, "Tea storage summary", "Tea overview", BODY))
        cur.execute("INSERT INTO session_archives(archive_id,session_id,account_id,owner_user_id,"
                    "owner_agent_id,abstract,overview) VALUES ('archive','session','upgrade','reader','agent',%s,%s)",
                    (BODY, BODY))
        cur.execute("INSERT INTO outbox_events(event_id,event_type,uri,account_id,payload) "
                    "VALUES (%s,'UPSERT_CONTEXT',%s,'upgrade',%s)", (event.event_id, URI, Json(event.payload)))
    return event.event_id


def run_service(dsn, event_id, restart):
    cfg = OgMemConfig(provider="mock", embedding_provider="mock", storage_backend="sql",
                      sql_dialect="opengauss", sql_connection_string=dsn, vector_db_type="opengauss",
                      opengauss_connection_string=dsn, opengauss_dimension=16, opengauss_table_name="release_vectors",
                      account_id=CTX.account_id, user_id=CTX.user_id, agent_id=CTX.agent_id)
    service = MemoryService(config=cfg)
    try:
        fs = service._get_context_fs()
        pool = service._get_shared_sql_pool()
        assert fs.read_node(URI, CTX).content == BODY
        outbox = service._get_worker_outbox_store(fs)
        if not restart:
            with closing(psycopg2.connect(dsn)) as conn, conn, conn.cursor() as cur:
                cur.execute("INSERT INTO cp_agents(account_id, agent_id, owner_user_id) "
                            "VALUES ('upgrade', 'agent', 'reader')")
            chinese_uri = "ctx://upgrade/users/reader/memories/entities/" + "茶" * 200
            node = ContextNode(chinese_uri, "MEMORY", "entity", 0, "user:reader", "", "", BODY)
            fs.write_node_with_outbox(node, CTX, outbox.build_write_event(node))
            assert fs.read_node(chinese_uri, CTX).content == BODY
        assert SQLSessionArchiveStore(pool=pool).read_archive(CTX.session_id, "archive", CTX).abstract == BODY
        identity = SQLControlPlaneStore(pool=pool).resolve_user_key("old-key", CTX.account_id)
        assert identity["user_id"] == CTX.user_id
        assert outbox.get_event(CTX.account_id, event_id).status == ("DONE" if restart else "PENDING")
        stats = service.drain_outbox_sync(CTX.account_id)
        assert stats["failed"] == 0
        assert stats["succeeded"] == (0 if restart else 2)
        assert outbox.get_event(CTX.account_id, event_id).status == "DONE"
        with OpenGaussVectorIndex(dsn, dimension=16, table_name="release_vectors", dialect="opengauss") as index:
            assert index.count(FILTERS) == 4
            vector = MockEmbedder(dimension=16).embed_texts([BODY])[0]
            hits = index.search_by_vector(vector, FILTERS, top_k=4)
            assert {hit.level for hit in hits} == {0, 2}
            assert any(hit.uri == URI + "/content.md" and hit.score > .99 for hit in hits)
            assert any("茶" in hit.uri and hit.level == 0 for hit in hits)
    finally:
        service.shutdown()


def test_upgrade_and_cold_restart():
    dsn = os.environ.get("OGMEM_SCHEMA_OPENGAUSS_TEST_DSN")
    if not dsn:
        pytest.skip("requires disposable openGauss database")
    namespace = sql.Identifier("release_" + uuid4().hex)
    with closing(psycopg2.connect(dsn)) as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SHOW sql_compatibility")
            if cur.fetchone()[0] != "A":
                pytest.skip("release scenario targets the default A mode")
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(namespace))
        try:
            scoped = psycopg2.extensions.make_dsn(dsn, options=f"-c search_path={namespace.string}")
            with closing(psycopg2.connect(scoped)) as old:
                event_id = seed(old)
            for phase in ("upgrade", "restart"):
                subprocess.run([sys.executable, "-m", "tests.integration.test_default_a_release", phase, event_id],
                               env={**os.environ, "RELEASE_DSN": scoped}, check=True, timeout=120)
        finally:
            with conn.cursor() as cur:
                cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(namespace))


if __name__ == "__main__":
    with tenant_scope(DBTenantScope.from_context(CTX)):
        run_service(os.environ["RELEASE_DSN"], sys.argv[2], sys.argv[1] == "restart")
