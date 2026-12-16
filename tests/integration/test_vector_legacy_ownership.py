"""Exercise legacy ownership after migration in a session-local vector table."""
import os
from contextlib import closing

import pytest

from providers.vector_index.opengauss_index import OpenGaussVectorIndex


def check_legacy_ownership(index):
    rows = """
      SELECT 'legacy' AS id, NULL::text AS account_id, NULL::text AS owner_space,
             '{"account_id":"acme","owner_space":"user:alice"}'::jsonb AS filters,
             NULL::text AS space_id
      UNION ALL SELECT 'modern', 'acme', 'user:alice', '{}'::jsonb, 'private'
      UNION ALL SELECT 'other-tenant', 'other', 'user:alice',
             '{"account_id":"acme","owner_space":"user:alice"}'::jsonb, 'private'
      UNION ALL SELECT 'other-owner', 'acme', 'user:bob',
             '{"account_id":"acme","owner_space":"user:alice"}'::jsonb, 'private'
      UNION ALL SELECT 'unowned', NULL, NULL, '{}'::jsonb, NULL
    """
    with index._connection_transaction() as conn, conn.cursor() as cur:
        cur.execute(f"""
            CREATE TEMP TABLE legacy_vectors AS
            SELECT *, id AS uri, NULL::text AS node_uri, NULL::text AS node_status,
                   NULL::text AS node_id
            FROM ({rows}) records
        """)
    assert index.migrate_legacy_rows()
    with index._connection_transaction(write=False) as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        for owner in ("user:alice", ["user:alice"]):
            for space, expected in ((None, {"legacy", "modern"}), ("private", {"modern"})):
                filters = {"account_id": "acme", "owner_space": owner}
                if space:
                    filters["space_id"] = space
                where, params = index._build_where(filters)
                cur.execute(f"SELECT id FROM legacy_vectors WHERE {where}", params)
                assert {r[0] for r in cur.fetchall()} == expected


def test_legacy_ownership_sql():
    dsn = os.environ.get("TEST_OPENGAUSS_CONNECTION_STRING")
    if not dsn:
        pytest.skip("TEST_OPENGAUSS_CONNECTION_STRING not set")
    from psycopg2.extensions import make_dsn

    scoped = make_dsn(dsn, options="-c search_path=pg_temp")
    with closing(OpenGaussVectorIndex(
        scoped, table_name="legacy_vectors", pool_size=1, initialize_schema=False,
    )) as index:
        check_legacy_ownership(index)
