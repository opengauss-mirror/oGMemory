# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""OpenGauss implementation of VectorIndex.

Supports efficient similarity search with HNSW indexing.
"""
import json
import logging
import re
from collections.abc import Sequence
from contextlib import contextmanager
from typing import Any

from core.clip_lookup import validate_clip_lookup
from core.errors import before_persistent_write
from core.interfaces import (
    VECTOR_MIGRATION_READ_METHODS,
    VECTOR_MIGRATION_RUNTIME_WRITES,
    VectorIndex,
)
from core.lexical import vector_hit_metadata
from core.models import SHARED_VECTOR_FILTER_FIELDS, IndexRecord, SeedHit, TypedQuery, VectorSearchBranch
from core.projection_ownership import current_projection_owner
from core.temporal import contains_time, seconds
from core.tenant_scope import current_tenant_scope
from core.transcript_lexical import SEARCH_FIELD, indexed_metadata, validate_transcript_request
from fs.sql_adapter.dialect import normalize_sql_dialect
from fs.sql_adapter.pool import (
    PoolAdapterMixin,
    is_connection_alive,
    resolve_connection_dialect,
    sql_transaction_outcome,
    sql_write_settled,
)
from providers.tenant_index import active_account, bind_index_scope, index_scope

try:
    import psycopg2
    from psycopg2.extras import Json, RealDictCursor
    OPENGAUSS_AVAILABLE = True
except ImportError:
    OPENGAUSS_AVAILABLE = False
    psycopg2 = None
    Json = None
    RealDictCursor = None

logger = logging.getLogger(__name__)


# Valid PostgreSQL identifier: letters, digits, underscore, must start with letter/underscore
_TABLE_NAME_PATTERN = re.compile(r'^[a-zA-Z_][a-zA-Z0-9_]*$')


def _validate_table_name(name: str) -> str:
    """Validate table name to prevent SQL injection.

    Args:
        name: Table name to validate

    Returns:
        The validated table name

    Raises:
        ValueError: If table name contains invalid characters
    """
    if not _TABLE_NAME_PATTERN.match(name):
        raise ValueError(
            f"Invalid table name '{name}'. "
            "Table names must be valid PostgreSQL identifiers: "
            "start with letter or underscore, contain only letters, digits, and underscores."
        )
    # Also protect against SQL keywords
    upper_name = name.upper()
    sql_keywords = {
        'SELECT', 'INSERT', 'UPDATE', 'DELETE', 'DROP', 'CREATE', 'ALTER',
        'TRUNCATE', 'GRANT', 'REVOKE', 'UNION', 'OR', 'AND', 'WHERE', 'FROM'
    }
    if upper_name in sql_keywords:
        raise ValueError(f"Table name '{name}' is a reserved SQL keyword")
    return name


def _vec_literal(vec: list[float]) -> str:
    """Convert vector to pgvector literal string."""
    return "[" + ",".join(f"{v:.8f}" for v in vec) + "]"


def _ensure_dict(val: Any) -> dict:
    """Ensure value is a dict."""
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        try:
            return json.loads(val)
        except (json.JSONDecodeError, TypeError):
            return {}
    return {}


_RECORD_METADATA_COLUMNS = "id, uri, level, text, filters, metadata, node_id"
_RECORD_COLUMNS = _RECORD_METADATA_COLUMNS + ", embedding"


class OpenGaussVectorIndex(PoolAdapterMixin, VectorIndex):
    """Vector-index implementation that targets openGauss (primary)
    and PostgreSQL+pgvector (single-DB convenience alias).

    The class is named ``OpenGaussVectorIndex`` because **openGauss
    is the recommended production target** — M3's benchmarks were
    validated against openGauss and deployments that already
    operate an openGauss cluster should keep using it without any
    code changes.

    As a convenience for deployments that prefer not to run a
    separate openGauss cluster, the same code path also runs
    against vanilla PostgreSQL 15+ with the pgvector extension.
    The ``m3.vector_index.backend`` config accepts both
    ``opengauss`` and ``pgvector`` (alias) and routes to this
    class either way; pick whichever backend you operate.

    The two backends diverge only on the extension bootstrap
    (in ``_ensure_table``):

    - **openGauss**: the configured dialect uses its built-in
      ``vector(N)`` type and HNSW ``vector_cosine_ops`` opclass.
    - **PostgreSQL 15+ with pgvector**: requires the
      ``pgvector/pgvector:pg16`` Docker image (or the
      ``pgvector`` package installed server-side). The CREATE
      EXTENSION call activates the extension; everything else is
      pgvector's standard SQL.

    ``psycopg2`` speaks the same wire protocol to both, so the rest
    of the class is backend-agnostic.

    Features:
        - HNSW indexing for fast approximate nearest neighbor search
        - Multi-tenant isolation via account_id filtering
        - Idempotent upsert with MERGE INTO (PG 15+ / openGauss)
        - Cosine similarity search
    """

    migration_runtime_writes = VECTOR_MIGRATION_RUNTIME_WRITES | {
        'migrate_legacy_rows', 'migration_identity', 'recovery_table',
        'trim_duplicate_embeddings'
    }

    migration_read_methods = VECTOR_MIGRATION_READ_METHODS | {
        'get_records', 'get_records_at_time', 'search_vector_batch',
        'get_records_by_clips', 'iter_records', 'iter_recovery_records', 'migration_record_count',
        'search', 'search_by_transcript',
        'validate_records'
    }

    def __init__(
        self,
        connection_string: str = "",
        dimension: int = 1536,
        table_name: str = "vector_index",
        pool_size: int = 5,
        pool=None,
        dialect=None,
        schema_connection_string=None,
        enforce_db_isolation=False,
        schema_grant_roles=(),
        *,
        initialize_schema: bool = True,
    ):
        """Initialize OpenGauss index.

        Args:
            connection_string: PostgreSQL connection string
            dimension: Embedding vector dimension (default 1536)
            table_name: Table name for vector storage (must be valid identifier)
            pool_size: Connection pool size (when pool is not provided)
            pool: Optional shared connection pool with matching SQL dialect
            dialect: Explicit dialect or auto detection; omitted inherits the pool or openGauss
            initialize_schema: Prepare the table, indexes and policies on startup.

        Raises:
            ImportError: If psycopg2 is not installed
            ValueError: If table_name is invalid
        """
        with before_persistent_write():
            from fs.sql_adapter.dialect import infer_sql_dialect_from_dsn

            requested_dialect = (
                pool.sql_dialect
                if (dialect is None or (pool is not None and normalize_sql_dialect(dialect) == "auto"))
                and pool is not None
                else (dialect or "opengauss")
            )
            if (
                (getattr(requested_dialect, "name", None) or normalize_sql_dialect(requested_dialect)) == "mysql"
                or infer_sql_dialect_from_dsn(connection_string) == "mysql"
            ):
                raise ValueError(
                    "OpenGaussVectorIndex requires openGauss or PostgreSQL with pgvector; "
                    "MySQL is not supported as a vector_db backend (use chroma, milvus, or memory)"
                )
            if not OPENGAUSS_AVAILABLE:
                raise ImportError(
                    "psycopg2 is required for OpenGaussVectorIndex. "
                    "Install with: pip install psycopg2-binary"
                )

            self._dimension = dimension
            self._table_name = _validate_table_name(table_name)
            dialect = resolve_connection_dialect(requested_dialect, connection_string)
            if dialect.name == "mysql":
                raise ValueError(
                    "OpenGaussVectorIndex requires openGauss or PostgreSQL with pgvector; "
                    "MySQL is not supported as a vector_db backend (use chroma, milvus, or memory)"
                )
            if pool is not None and pool.sql_dialect.name != dialect.name:
                raise ValueError("vector index dialect must match shared pool dialect")
            self._owns_shared_pool = pool is None and bool(schema_connection_string or enforce_db_isolation)
            if self._owns_shared_pool:
                from fs.sql_adapter.pool import SharedConnectionPool
                pool = SharedConnectionPool(
                    connection_string, pool_size=pool_size, dialect=dialect,
                    schema_connection_string=schema_connection_string,
                    enforce_db_isolation=enforce_db_isolation,
                    schema_grant_roles=schema_grant_roles,
                )
            self._init_pool(pool, connection_string, pool_size, dialect=dialect)

        if initialize_schema:
            self._ensure_table()

    def _ensure_table(self) -> None:
        """Create the vector_index table and indexes if they don't exist.

        Also adds missing columns. Legacy data backfills are an explicit
        one-time migration (scripts/migrate_vector_index.py).

        The ``video_id`` / ``extractor_type`` / ``before_clip`` columns
        are M3-specific scope columns: they let the index push the QA
        evaluation boundary (``ClipScope``) down to SQL instead of
        loading every candidate into Python and filtering post-hoc.
        Records written before this migration land with NULL on these
        columns; bounded searches exclude unknown provenance. Re-index
        legacy records before using clip or second-level boundaries.

        This class is named ``OpenGaussVectorIndex`` for historical
        reasons (the M3 pipeline was originally written against an
        openGauss deployment) but the same code runs against vanilla
        PostgreSQL 15+ with the pgvector extension. The ``CREATE
        EXTENSION vector`` statement below is the only piece that
        differs:

        - **PostgreSQL + pgvector**: required. The extension ships the
          ``vector(N)`` type and the HNSW ``vector_cosine_ops`` opclass
          referenced below. We try to create it idempotently and rely
          on the fact that ``CREATE EXTENSION IF NOT EXISTS`` is a
          no-op when the extension is already installed (e.g. via the
          ``pgvector/pgvector:pg16`` Docker image, where the bits are
          preloaded into ``shared_preload_libraries``).
        - **openGauss**: the configured dialect uses its built-in
          ``vector(N)`` type and HNSW opclass directly.

        ``psycopg2`` talks the same wire protocol to both servers, so
        nothing else in this class needs to special-case the backend.
        """
        with self._schema_connection() as conn:
            try:
                self._bootstrap_table(conn)
            except Exception as exc:
                raise RuntimeError(
                    f"OpenGaussVectorIndex initialization failed for table "
                    f"'{self._table_name}' (dim={self._dimension}): {exc}"
                ) from exc
        logger.info("Table '%s' ensured (dim=%d)", self._table_name, self._dimension)

    def _bootstrap_table(self, conn) -> None:
        tbl = self._table_name
        dim = self._dimension
        with sql_transaction_outcome(conn):
            if self.sql_dialect.name == "postgresql":
                try:
                    with conn.cursor() as cur:
                        cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
                    conn.commit()
                except Exception as exc:
                    conn.rollback()
                    logger.debug("CREATE EXTENSION vector unavailable: %s", exc)
            with conn.cursor() as cur:
                self.sql_dialect.prepare_namespace(cur)
                cur.execute(f"""
                    CREATE TABLE IF NOT EXISTS {tbl} (
                        id            VARCHAR(16) PRIMARY KEY,
                        uri           TEXT NOT NULL,
                        level         INTEGER NOT NULL,
                        text          TEXT NOT NULL,
                        embedding     vector({dim}) NOT NULL,
                        filters       JSONB NOT NULL,
                        metadata      JSONB NOT NULL DEFAULT '{{}}',
                        account_id    VARCHAR(128) NOT NULL,
                        owner_space   VARCHAR(128) NOT NULL,
                        node_uri      TEXT,
                        record_kind   VARCHAR(32) DEFAULT 'node_content',
                        node_status   VARCHAR(16) DEFAULT 'active',
                        space_id      UUID,
                        video_id      VARCHAR(128),
                        extractor_type VARCHAR(64),
                        before_clip   INTEGER,
                        created_at    TIMESTAMPTZ DEFAULT NOW(),
                        updated_at    TIMESTAMPTZ DEFAULT NOW()
                    )
                """)

                # Upgrade path: add columns to pre-existing tables
                for col, col_type in [
                    ("account_id", "VARCHAR(128)"),
                    ("owner_space", "VARCHAR(128)"),
                    ("node_uri",    "TEXT"),
                    ("node_id",     "UUID"),
                    ("record_kind", "VARCHAR(32) DEFAULT 'node_content'"),
                    ("node_status", "VARCHAR(16) DEFAULT 'active'"),
                    ("space_id",    "UUID"),
                    ("video_id",    "VARCHAR(128)"),
                    ("extractor_type", "VARCHAR(64)"),
                    ("before_clip", "INTEGER"),
                ]:
                    cur.execute(
                        self.sql_dialect.prepare_schema(
                            f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} {col_type};"
                        )
                    )

                self.sql_dialect.upgrade_vector_table(cur, tbl, ("uri", "node_uri"))

                from fs.sql_adapter.tenant_rls import owner_policy_sql
                cur.execute(self.sql_dialect.prepare_schema(owner_policy_sql(tbl, legacy_owner_aliases=True)))

                cur.execute(f"""
                    CREATE INDEX IF NOT EXISTS idx_{tbl}_account
                        ON {tbl} (account_id)
                """)
                cur.execute(f"""
                    CREATE INDEX IF NOT EXISTS idx_{tbl}_level
                        ON {tbl} (level)
                """)
                cur.execute(f"""
                    CREATE INDEX IF NOT EXISTS idx_{tbl}_filters_gin
                        ON {tbl} USING GIN (filters)
                """)
                cur.execute(f"""
                    CREATE INDEX IF NOT EXISTS idx_{tbl}_embedding_hnsw
                        ON {tbl} USING hnsw (embedding vector_cosine_ops)
                """)
                cur.execute(f"""
                    CREATE INDEX IF NOT EXISTS idx_{tbl}_space_id
                        ON {tbl} (account_id, space_id)
                        WHERE space_id IS NOT NULL
                """)
                cur.execute(f"""
                    CREATE INDEX IF NOT EXISTS idx_{tbl}_node_id
                        ON {tbl} (node_id)
                        WHERE node_id IS NOT NULL
                """)
                # M3 scope columns. Composite indexes keyed on account_id
                # first so the planner can use them in tandem with the
                # tenant filter without an extra sort.
                cur.execute(f"""
                    CREATE INDEX IF NOT EXISTS idx_{tbl}_video_id
                        ON {tbl} (account_id, video_id)
                        WHERE video_id IS NOT NULL
                """)
                cur.execute(f"""
                    CREATE INDEX IF NOT EXISTS idx_{tbl}_extractor_type
                        ON {tbl} (account_id, extractor_type)
                        WHERE extractor_type IS NOT NULL
                """)
                cur.execute(f"""
                    CREATE INDEX IF NOT EXISTS idx_{tbl}_before_clip
                        ON {tbl} (account_id, video_id, before_clip)
                        WHERE before_clip IS NOT NULL
                """)

    def migrate_legacy_rows(self) -> bool:
        """Run the legacy backfill once, atomically with its completion marker.

        Operators run this during a maintenance window, not at application boot.
        The ledger lock serializes concurrent migration commands; a failed
        migration rolls back both the data changes and the completion marker.
        """
        tbl = self._table_name
        with self._connection_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute("""CREATE TABLE IF NOT EXISTS ogmem_vector_migrations (
                    table_name TEXT NOT NULL, migration TEXT NOT NULL,
                    completed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (table_name, migration))""")
                cur.execute("LOCK TABLE ogmem_vector_migrations IN EXCLUSIVE MODE")
                key = (tbl, "legacy_columns_v2")
                cur.execute("""SELECT 1 FROM ogmem_vector_migrations
                    WHERE table_name = %s AND migration = %s""", key)
                if cur.fetchone() is not None:
                    return False
                account = "COALESCE(account_id, filters->>'account_id')"
                owner = "COALESCE(owner_space, filters->>'owner_space')"
                incomplete = "(account_id IS NULL OR owner_space IS NULL OR node_uri IS NULL OR node_status IS NULL)"
                cur.execute(f"""
                    SELECT DISTINCT {account} FROM {tbl}
                    WHERE {incomplete} AND NULLIF({account}, '') IS NOT NULL
                      AND NULLIF({owner}, '') IS NOT NULL
                    ORDER BY 1
                """)
                for (account_id,) in cur.fetchall():
                    self.bind_tenant(conn, account_id)
                    cur.execute(f"""
                        UPDATE {tbl} SET
                            account_id = {account},
                            owner_space = {owner},
                            node_uri = COALESCE(node_uri, uri),
                            node_status = COALESCE(node_status, 'active')
                        WHERE {account} = %s AND {incomplete} AND NULLIF({owner}, '') IS NOT NULL
                    """, (account_id,))
                cur.execute("""SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema() AND table_name = 'context_nodes'
                      AND column_name = 'node_id'""")
                if cur.fetchone() is not None:
                    cur.execute(f"""
                        SELECT DISTINCT account_id FROM {tbl}
                        WHERE node_id IS NULL AND account_id IS NOT NULL AND node_uri IS NOT NULL
                    """)
                    # Legacy context nodes are visible only within their tenant's RLS scope.
                    for (account_id,) in cur.fetchall():
                        self.bind_tenant(conn, account_id)
                        cur.execute(f"""
                            UPDATE {tbl} vi SET node_id = cn.node_id
                            FROM context_nodes cn
                            WHERE vi.node_uri = cn.uri AND vi.node_id IS NULL
                              AND vi.account_id = %s AND vi.account_id = cn.account_id
                        """, (account_id,))
                        cur.execute(f"""
                            UPDATE {tbl} vi SET node_id = cn.node_id
                            FROM context_nodes cn
                            WHERE vi.node_id IS NULL
                              AND vi.node_uri LIKE '%%/content.md'
                              AND cn.uri = substring(vi.node_uri from '^(.+)/content[.]md')
                              AND vi.account_id = %s AND vi.account_id = cn.account_id
                        """, (account_id,))
                cur.execute("""INSERT INTO ogmem_vector_migrations (table_name, migration)
                    VALUES (%s, %s)""", key)
            return True

    def trim_duplicate_embeddings(self) -> int:
        """Compact existing metadata using the stored vector as the source."""
        tbl = self._table_name
        duplicate = "metadata ? '_embedding' AND embedding IS NOT NULL"
        changed = 0
        with self._connection_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(f"""
                    SELECT DISTINCT account_id FROM {tbl}
                    WHERE {duplicate} AND NULLIF(account_id, '') IS NOT NULL
                    ORDER BY account_id
                """)
                for (account_id,) in cur.fetchall():
                    self.bind_tenant(conn, account_id)
                    cur.execute(f"""
                        UPDATE {tbl} SET metadata = metadata - '_embedding'
                        WHERE account_id = %s AND {duplicate}
                    """, (account_id,))
                    changed += cur.rowcount
        return changed

    def _create_connection(self):
        """Open a connection using this module's psycopg2 reference.

        Tests patch ``providers.vector_index.opengauss_index.psycopg2`` at
        module level, so the mixin's pool-module reference would bypass
        the mock. ``connect_timeout`` bounds hung connect() calls (dev:
        recover MCP query connections after database restarts).
        """
        return psycopg2.connect(self._connection_string, connect_timeout=10)

    def _pooled_connection_alive(self, conn) -> bool:
        """dev fix (!344): validate pooled connections with a round trip.

        A pooled connection can be dead without ``closed`` being set
        (server restart / network drop); ``is_connection_alive`` discards
        such connections on borrow instead of handing them to the caller.
        Fresh connections from ``_create_connection`` are not validated
        (matching dev's class-local pool semantics).
        """
        return is_connection_alive(conn)

    @staticmethod
    def _reset_connection(conn):
        """End the index transaction before the connection becomes idle."""
        # Pure reset only — must not reference self (staticmethod). Slot
        # release for the bounded standalone pool happens in
        # _return_connection after this reset; the shared pool releases
        # its own slots in _return_shared_connection.
        if conn.closed != 0:
            return
        try:
            if conn.info.transaction_status != psycopg2.extensions.TRANSACTION_STATUS_IDLE:
                conn.rollback()
        except Exception:
            conn.close()

    def _return_shared_connection(self, conn):
        try:
            self._reset_connection(conn)
        finally:
            self._shared_pool.return_connection(conn)

    def _return_connection(self, conn):
        """Return a connection to the pool, rolling back dirty transactions.

        openGauss can leave a connection inside an open transaction after
        errors; a dirty pooled connection would poison the next borrower,
        so reset it first, then hand it to the bounded standalone pool
        (lock + semaphore slot release live in the mixin).
        """
        self._reset_connection(conn)
        self._standalone_return_connection(conn)

    def _lock_projection(self, cur, ids):
        check = current_projection_owner()
        if check is not None:
            for record_id in sorted(set(ids)):
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                            (self._table_name, record_id))
            check()

    @staticmethod
    def _stored_metadata(record):
        # Legacy SQL predicates read category/type from metadata as well.
        metadata = {key: value for key, value in record.metadata.items() if key != "_embedding"}
        return indexed_metadata({**metadata, **{
            key: record.filters[key] for key in ("category", "context_type")
            if key in record.filters
        }})

    def validate_records(self, records: list[IndexRecord]) -> None:
        """Validate the actual SQL projection before migration writes content."""
        from core.sql_payload import validate_sql_strings

        for record in records:
            validate_sql_strings([
                record.id, record.uri, record.text, record.filters,
                self._stored_metadata(record),
            ])

    def upsert(self, records: list[IndexRecord]) -> None:
        """Add or update records in the index.

        Uses MERGE INTO for openGauss compatibility (ON CONFLICT not supported).
        Confirmed failures are skipped only outside strict outbox projection.
        """
        if not records:
            return

        with self._borrowed_connection() as conn:
            for record in records:
                with before_persistent_write():
                    embedding = record.metadata.get("_embedding")
                    if embedding is None:
                        logger.warning("Skipping record %s: missing '_embedding'", record.id)
                        continue

                    embedding_str = _vec_literal(embedding)
                    filters_json = Json(record.filters)
                    metadata_json = Json(self._stored_metadata(record))

                    # Extract explicit security columns from filters
                    acct = record.filters.get("account_id")
                    owner = record.filters.get("owner_space")
                    index_scope({"account_id": acct, "owner_space": owner}, require_owner=True)
                    kind = record.metadata.get("record_kind", "node_content")
                    space_id = record.filters.get("space_id")
                    node_id = record.metadata.get("node_id")
                    # M3 scope columns. Prefer the record's scope filters,
                    # with metadata as a fallback for older writers.
                    # Mirror them to dedicated SQL columns so
                    # the WHERE clause can index-scan instead of doing
                    # ``metadata @> '{"video_id": ...}'::jsonb`` for every
                    # call. None is preserved (NOT coerced to empty string)
                    # so partial indexes still cover the populated rows.
                    video_id = record.filters.get("video_id", record.metadata.get("video_id"))
                    extractor_type = record.filters.get(
                        "extractor_type", record.metadata.get("extractor_type")
                    )
                    before_clip = record.metadata.get("before_clip")

                try:
                    with sql_transaction_outcome(conn), conn.cursor() as cur:
                        bind_index_scope(conn, {"account_id": acct, "owner_space": owner}, require_owner=True)
                        self._lock_projection(cur, [record.id])
                        # IDs should already be account-scoped. Fail closed on
                        # a legacy/global ID collision: it must hit the unique
                        # constraint, never overwrite another tenant's row.
                        cur.execute(f"""
                            MERGE INTO {self._table_name} t
                            USING (SELECT %s AS id, %s AS account_id) s
                            ON t.id = s.id AND t.account_id = s.account_id
                            WHEN MATCHED THEN UPDATE SET
                                uri = %s,
                                level = %s,
                                text = %s,
                                embedding = %s::vector,
                                filters = %s,
                                metadata = %s,
                                owner_space = %s,
                                node_uri = %s,
                                node_id = COALESCE(%s, t.node_id),
                                record_kind = %s,
                                node_status = 'active',
                                space_id = %s,
                                video_id = %s,
                                extractor_type = %s,
                                before_clip = %s,
                                updated_at = NOW()
                            WHEN NOT MATCHED THEN INSERT
                                (id, uri, level, text, embedding, filters, metadata,
                                 account_id, owner_space, node_uri, node_id, record_kind,
                                 node_status, space_id, video_id, extractor_type,
                                 before_clip)
                            VALUES (%s, %s, %s, %s, %s::vector, %s, %s,
                                    %s, %s, %s, %s, %s, 'active', %s,
                                    %s, %s, %s)
                        """, (
                            record.id, acct,
                            record.uri, record.level, record.text,
                            embedding_str, filters_json, metadata_json,
                            owner, record.uri, node_id, kind, space_id,
                            video_id, extractor_type, before_clip,
                            record.id, record.uri, record.level, record.text,
                            embedding_str, filters_json, metadata_json,
                            acct, owner, record.uri, node_id, kind, space_id,
                            video_id, extractor_type, before_clip,
                        ))
                except Exception as exc:
                    logger.warning(
                        "Upsert failed for record %s (uri=%s), transaction failed: %s",
                        record.id, record.uri, exc,
                    )
                    if current_projection_owner() is not None or not sql_write_settled(exc):
                        raise

    def get_records_by_clips(self, filters: dict[str, Any], clip_ids: list[int]) -> list[IndexRecord]:
        clips = validate_clip_lookup(filters, clip_ids)
        if not clips:
            return []
        where, params = self._build_where(filters)
        params["clip_ids"] = clips
        conn = self._get_connection()
        try:
            bind_index_scope(conn, filters)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(f"""
                    SELECT id, uri, level, text, filters, metadata
                    FROM {self._table_name}
                    WHERE {where} AND before_clip = ANY(%(clip_ids)s)
                    ORDER BY before_clip ASC, uri ASC
                """, params)
                rows = cur.fetchall()
        finally:
            conn.rollback()
            self._return_connection(conn)
        return [IndexRecord(
            id=str(row["id"]), uri=str(row["uri"]), level=int(row["level"]),
            text=row.get("text") or "", filters=_ensure_dict(row.get("filters")),
            metadata=_ensure_dict(row.get("metadata")),
        ) for row in rows]

    def get_records_at_time(self, filters: dict[str, Any], timestamp: float) -> list[IndexRecord]:
        """Find crossing intervals using guarded numeric SQL, not vector top-k."""
        validate_clip_lookup(filters, [])
        timestamp = seconds(timestamp)
        where, params = self._build_where(filters)
        params["at_sec"] = timestamp

        def numeric(key):
            expr = f"metadata->>'{key}'"
            return (
                f"(CASE WHEN length({expr}) <= 64 AND "
                f"{expr} ~ '^[0-9]+([.][0-9]+)?([eE][+-]?[0-9]{{1,3}})?$' "
                f"THEN ({expr})::numeric ELSE NULL END)"
            )

        start = numeric("source_start_sec")
        duration = numeric("source_duration_sec")
        conn = self._get_connection()
        try:
            bind_index_scope(conn, filters)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(f"""
                    SELECT id, uri, level, text, filters, metadata
                    FROM {self._table_name}
                    WHERE {where}
                      AND {start} <= %(at_sec)s
                      AND {start} + {duration} > %(at_sec)s
                    ORDER BY uri ASC
                """, params)
                rows = cur.fetchall()
        finally:
            conn.rollback()
            self._return_connection(conn)
        records = [IndexRecord(
            id=str(row["id"]), uri=str(row["uri"]), level=int(row["level"]),
            text=row.get("text") or "", filters=_ensure_dict(row.get("filters")),
            metadata=_ensure_dict(row.get("metadata")),
        ) for row in rows]
        # Reject inconsistent source_end_sec and invalid legacy provenance too.
        return [record for record in records if contains_time(record.metadata, timestamp)]

    @contextmanager
    def _migration_connection(self):
        if current_tenant_scope() is not None:
            raise PermissionError("vector migration requires an offline administrator")
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(self.sql_dialect.migration_admin_query)
                if not cur.fetchone()[0]:
                    raise PermissionError("vector migration requires a database administrator with RLS bypass")
            yield conn
        finally:
            self._return_connection(conn)

    @contextmanager
    def recovery_table(self):
        """Resolve the relation on the same connection used to copy its physical rows."""
        with self._migration_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT n.nspname,c.relname FROM pg_class c "
                            "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.oid=%s::regclass",
                            (self._table_name,))
                schema, table = cur.fetchone()
            yield conn, schema, table

    migration_backup_format = "sql-table"

    def migration_identity(self) -> dict:
        from fs.sql_adapter.resource_identity import sql_resource_identity

        conn = self._get_connection()
        try:
            return {"backend": self._sql_dialect, "dimension": self._dimension,
                    **sql_resource_identity(conn, [self._table_name])}
        finally:
            self._return_connection(conn)

    def check_migration_target(self, *, empty=True, include_embedding=True) -> None:
        with self._migration_connection() as conn, conn.cursor() as cur:
            if empty:
                cur.execute(f"SELECT 1 FROM {self._table_name} LIMIT 1")
                if cur.fetchone():
                    raise ValueError("target vector index is not empty")
            cur.execute(
                "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
                "WHERE attrelid=%s::regclass AND attname='embedding' AND NOT attisdropped",
                (self._table_name,),
            )
            row = cur.fetchone()
            if not row or row[0] != f"vector({self._dimension})":
                raise ValueError("target stored vector dimension differs from configuration")

    def migration_record_count(self) -> int:
        with self._migration_connection() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) FROM {self._table_name}")
            return cur.fetchone()[0]

    def get_record(
        self, record_id: str, *, account_id: str = "", include_embedding: bool = True,
    ) -> IndexRecord | None:
        """Fetch one :class:`IndexRecord` by id.

        Returns ``None`` when no row matches. Used by
        :class:`m3.search.EpisodicSearcher` to recover the full
        ``text`` field of an index hit — ``search_by_vector`` only
        surfaces a 200-char abstract to keep the SeedHit payload
        small, but the QA evidence renderer needs the entire text.

        One round-trip per top-k hit, expected small (top_k typically
        ≤ 16). Avoids forcing the EpisodicSearcher to maintain a
        local mirror of the index.
        """
        if not record_id:
            return None
        account = active_account(account_id)
        conn = self._get_connection()
        try:
            bind_index_scope(conn, {"account_id": account})
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    f"""
                    SELECT {_RECORD_COLUMNS if include_embedding else _RECORD_METADATA_COLUMNS}
                    FROM {self._table_name}
                    WHERE account_id = %(account)s AND id = %(rid)s
                    """,
                    {"account": account, "rid": record_id},
                )
                row = cur.fetchone()
        finally:
            conn.rollback()
            self._return_connection(conn)
        if row is None:
            return None
        return self._row_to_record(row)

    def get_records(self, record_ids: list[str], *, account_id: str = "") -> list[IndexRecord | None]:
        """Read stored vectors in one round-trip, preserving input order."""
        if not record_ids:
            return []
        account = active_account(account_id)
        conn = self._get_connection()
        try:
            bind_index_scope(conn, {"account_id": account})
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    f"SELECT {_RECORD_COLUMNS} FROM {self._table_name} WHERE account_id = %s AND id = ANY(%s)",
                    (account, record_ids),
                )
                rows = cur.fetchall()
        finally:
            conn.rollback()
            self._return_connection(conn)
        records = {str(row["id"]):self._row_to_record(row) for row in rows}
        return [records.get(record_id) for record_id in record_ids]

    def iter_records(self, batch_size: int = 256, *, account_id: str = ""):
        """Bounded keyset scan of records while the caller holds maintenance."""
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError("batch_size must be a positive integer")
        account = active_account(account_id)
        conn = self._get_connection()
        try:
            bind_index_scope(conn, {"account_id": account})
            yield from self._scan_records(conn, batch_size, account_id=account)
        finally:
            conn.rollback()
            self._return_connection(conn)

    def iter_recovery_records(self):
        with self._migration_connection() as conn:
            yield from self._scan_records(conn, 256)

    def _scan_records(self, conn, batch_size, *, account_id=None):
        scope_sql = ["account_id = %s"] if account_id is not None else []
        scope_params = [account_id] if account_id is not None else []
        last = None
        while True:
            terms = scope_sql + (["id > %s"] if last is not None else [])
            params = scope_params + ([last] if last is not None else [])
            where = "WHERE " + " AND ".join(terms) if terms else ""
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    f"SELECT {_RECORD_COLUMNS} "
                    f"FROM {self._table_name} {where} ORDER BY id LIMIT %s", [*params, batch_size],
                )
                rows = cur.fetchall()
            if not rows:
                return
            for row in rows:
                yield self._row_to_record(row)
            last = rows[-1]["id"]

    @staticmethod
    def _row_to_record(row):
        meta = _ensure_dict(row.get("metadata"))
        if row.get("node_id") is not None:
            # Recovery preserves legacy SQL-only identity without changing get_record().
            meta["node_id"] = str(row["node_id"])
        filt = _ensure_dict(row.get("filters"))
        embedding = row.get("embedding")
        # ``embedding`` comes back as a pgvector string like
        # ``[0.1,0.2,...]``; round-trip through the literal parser so
        # callers get a plain list[float]. The OpenGaussVectorIndex
        # stores it via ``_vec_literal`` which produces the same
        # format.
        emb_list: list[float] | None = None
        if isinstance(embedding, str):
            try:
                emb_list = [float(x) for x in embedding.strip("[]").split(",") if x.strip()]
            except ValueError:
                emb_list = None
        elif isinstance(embedding, (list, tuple)):
            emb_list = [float(x) for x in embedding]
        # Restore the IndexRecord embedding from the vector column.
        if emb_list is not None and "_embedding" not in meta:
            meta["_embedding"] = emb_list
        return IndexRecord(
            id=str(row["id"]),
            uri=str(row["uri"]),
            level=int(row["level"]),
            text=row["text"] or "",
            filters=filt,
            metadata=meta,
        )

    def delete(self, ids: list[str], *, account_id: str = "") -> None:
        """Remove records from the index."""
        if not ids:
            return

        account = active_account(account_id)
        with self._connection_transaction() as conn:
            bind_index_scope(conn, {"account_id": account})
            with conn.cursor() as cur:
                self._lock_projection(cur, ids)
                cur.execute(
                    f"DELETE FROM {self._table_name} WHERE account_id = %s AND id = ANY(%s)",
                    (account, ids),
                )

    def _build_vector_branch_sql(
        self, branch: VectorSearchBranch, prefix: str = "", *, include_distance: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        where, params = self._build_where(branch.filters)
        if branch.parent_uri is not None:
            where += " AND metadata->>'parent_uri' = %(parent_uri)s"
            params["parent_uri"] = branch.parent_uri
        params["topk"] = branch.top_k
        where = where.replace("%(", f"%({prefix}")
        dist_col = ", embedding <=> %(qvec)s::vector AS _dist" if include_distance else ""
        sql = f"""
            SELECT id, uri, level, text, filters, metadata, node_id, owner_space,
                   1 - (embedding <=> %(qvec)s::vector) AS score{dist_col}
            FROM {self._table_name}
            WHERE {where}
            ORDER BY embedding <=> %(qvec)s::vector
            LIMIT %({prefix}topk)s
        """
        return sql, {prefix + key: value for key, value in params.items()}

    def search_vector_batch(
        self, query_vector: list[float], requests: Sequence[VectorSearchBranch],
    ) -> list[list[SeedHit]] | None:
        """Use per-branch queries during guarded sessions."""
        from fs.sql_adapter.session_mutation import active_session_guard

        if active_session_guard() is not None:
            return None
        if not requests:
            return []
        scope = index_scope(requests[0].filters, require_owner=True)
        params = {"qvec": _vec_literal(query_vector)}
        branches = []
        for i, request in enumerate(requests):
            if i and index_scope(request.filters, require_owner=True) != scope:
                raise PermissionError("vector batch requires a shared tenant scope")
            sql, values = self._build_vector_branch_sql(request, f"b{i}_", include_distance=True)
            params.update(values)
            branches.append(f"SELECT {i} AS branch_id, hits.* FROM ({sql}) hits")
        sql = " UNION ALL ".join(branches) + " ORDER BY branch_id, _dist ASC"
        rows = self._query_vector_rows(sql, params, requests[0].filters)
        groups: list[list[SeedHit]] = [[] for _ in requests]
        for row in rows:
            groups[row["branch_id"]].append(self._row_to_hit(row))
        return groups

    def search_by_vector(
        self,
        query_vector: list[float],
        filters: dict[str, Any],
        top_k: int,
    ) -> list[SeedHit]:
        """Low-level vector search returning SeedHit."""
        return self._search_vector_branch(query_vector, VectorSearchBranch(filters, top_k))

    def _search_vector_branch(self, query_vector: list[float], branch: VectorSearchBranch) -> list[SeedHit]:
        sql, params = self._build_vector_branch_sql(branch)
        params["qvec"] = _vec_literal(query_vector)
        rows = self._query_vector_rows(sql, params, branch.filters)
        return [self._row_to_hit(r) for r in rows]

    def _query_vector_rows(
        self, sql: str, params: dict[str, Any], scope: dict[str, Any],
    ) -> list[dict[str, Any]]:
        with self._borrowed_connection() as conn:
            bind_index_scope(conn, scope, require_owner=True)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(sql, params)
                rows: list[dict[str, Any]] = cur.fetchall()
                return rows

    def search_by_transcript(self, query: str, filters: dict[str, Any], top_k: int) -> list[SeedHit]:
        """Scoped token-coverage baseline over ASR, independent of vector top-k.

        Uses a derived JSONB field populated on upsert. Old rows must be
        re-upserted; no fallback to descriptions or unscoped Python scanning.
        This is a per-video SQL scan, not an inverted full-text index.
        """
        terms = validate_transcript_request(query, filters, top_k)
        if not terms:
            return []
        where, params = self._build_where(filters)
        params["topk"] = top_k
        parts = []
        for i, term in enumerate(terms):
            # Both SQL and Python match complete normalized word tokens.
            params[f"lex_{i}"] = f" {term} "
            parts.append(
                f"CASE WHEN POSITION(%(lex_{i})s IN "
                f"COALESCE(metadata->>'{SEARCH_FIELD}', '')) > 0 THEN 1.0 ELSE 0.0 END"
            )
        score = "(" + " + ".join(parts) + f") / {len(terms)}"
        sql = f"""
            SELECT id, uri, level, text, filters, metadata, node_id, {score} AS score
            FROM {self._table_name}
            WHERE {where} AND ({score}) > 0
            ORDER BY score DESC, uri ASC
            LIMIT %(topk)s
        """
        conn = self._get_connection()
        try:
            bind_index_scope(conn, filters, require_owner=True)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(sql, params)
                rows = cur.fetchall()
        finally:
            conn.rollback()
            self._return_connection(conn)
        return [self._row_to_hit(row) for row in rows]

    def get_embeddings(
        self,
        uris: list[str],
        filters: dict[str, Any],
        level: int = 0,
        *, expected_texts: dict[str, str] | None = None,
    ) -> dict[str, list[float]]:
        if not uris:
            return {}
        where, params = self._build_where({**filters, "level": level})
        params["uris"] = uris
        conn = self._get_connection()
        try:
            bind_index_scope(conn, filters)
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT uri, embedding::text{', text' if expected_texts is not None else ''} FROM {self._table_name} "
                    f"WHERE {where} AND uri=ANY(%(uris)s)",
                    params,
                )
                rows = cur.fetchall()
        finally:
            self._return_connection(conn)
        output: dict[str, list[float]] = {}
        for uri, raw, *source in rows:
            if expected_texts is not None and (not source or source[0] != expected_texts.get(str(uri))):
                continue
            text = str(raw).strip().strip("[]")
            output[str(uri)] = [float(value) for value in text.split(",") if value]
        return output

    def search_children(
        self,
        parent_uri: str,
        query_vector: list[float],
        filters: dict[str, Any],
        top_k: int,
    ) -> list[SeedHit]:
        """Search immediate children of parent_uri."""
        return self._search_vector_branch(query_vector, VectorSearchBranch(filters, top_k, parent_uri))

    @staticmethod
    def _build_where(f: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Build predicates from canonical tenant and owner columns."""
        clauses: list[str] = []
        params: dict[str, Any] = {}

        if "account_id" in f:
            clauses.append("account_id = %(f_account_id)s")
            params["f_account_id"] = f["account_id"]
        if "owner_space" in f:
            owner = f["owner_space"]
            if isinstance(owner, list):
                clauses.append("owner_space = ANY(%(f_owner_space)s)")
            else:
                clauses.append("owner_space = %(f_owner_space)s")
            params["f_owner_space"] = owner
        # Shared projections keep their authoritative scope and revision in
        # filters, independently of descriptive metadata.
        for key in SHARED_VECTOR_FILTER_FIELDS:
            if key in f:
                clauses.append(f"filters @> %(f_{key})s::jsonb")
                params[f"f_{key}"] = json.dumps({key: f[key]})
        if "resource_type" in f:
            resource_type = f["resource_type"]
            if isinstance(resource_type, list):
                clauses.append("filters->>'resource_type' = ANY(%(f_resource_type)s)")
            else:
                clauses.append("filters->>'resource_type' = %(f_resource_type)s")
            params["f_resource_type"] = resource_type
        if "context_type" in f:
            ct = f["context_type"]
            if isinstance(ct, list):
                clauses.append("metadata->>'context_type' = ANY(%(f_ctx_type)s)")
            else:
                clauses.append("metadata @> %(f_ctx_type)s::jsonb")
                ct = json.dumps({"context_type": ct})
            params["f_ctx_type"] = ct
        if "memory_directory" in f:
            clauses.append("""CASE WHEN split_part(uri, '/', 6) = 'memories'
                THEN split_part(uri, '/', 7) ELSE split_part(uri, '/', 6) END
                = ANY(%(f_memory_directory)s)""")
            params["f_memory_directory"] = f["memory_directory"]
        if "category" in f:
            cat = f["category"]
            if isinstance(cat, list):
                clauses.append("metadata->>'category' = ANY(%(f_category)s)")
            else:
                clauses.append("metadata @> %(f_category)s::jsonb")
                cat = json.dumps({"category": cat})
            params["f_category"] = cat
        if "level" in f:
            lvl = f["level"]
            if isinstance(lvl, list):
                clauses.append("level = ANY(%(f_level)s)")
            else:
                clauses.append("level = %(f_level)s")
            params["f_level"] = lvl
        for key in ("record_kind", "representation_version"):
            if key in f:
                clauses.append(f"metadata->>'{key}' = %(f_{key})s")
                params[f"f_{key}"] = f[key]
        if "space_id" in f:
            sid = f["space_id"]
            if isinstance(sid, list):
                # Strict space isolation: legacy records with NULL space_id
                # are NOT auto-matched — they would silently bypass the
                # caller's space grant. Backfill them or exclude them.
                clauses.append("space_id = ANY(%(f_space_id)s)")
            else:
                clauses.append("space_id = %(f_space_id)s")
            params["f_space_id"] = sid
        # --- M3 scope columns ---------------------------------------------
        # ``video_id`` is exact-match: M3-Bench evaluates one video at a
        # time, so cross-video bleed is a correctness bug, not a perf
        # issue.
        if "video_id" in f:
            clauses.append("video_id = %(f_video_id)s")
            params["f_video_id"] = f["video_id"]
        # ``extractor_type`` follows the same scalar/list convention as
        # ``space_id``: M3 currently passes a single string, but the
        # adapter may pass a tuple via ``extractor_types`` and we want
        # ONE-clause to do it.
        if "extractor_type" in f:
            et = f["extractor_type"]
            if isinstance(et, list):
                clauses.append("extractor_type = ANY(%(f_extractor_type)s)")
                params["f_extractor_type"] = et
            else:
                clauses.append("extractor_type = %(f_extractor_type)s")
                params["f_extractor_type"] = et
        # Unknown clip provenance is not safe under a clip bound.
        if "before_clip" in f:
            clauses.append(
                "before_clip <= %(f_before_clip)s"
            )
            params["f_before_clip"] = f["before_clip"]

        if "before_sec" in f:
            params["f_before_sec"] = seconds(f["before_sec"])
            # Canonical finite numbers written by the indexer. CASE guards
            # casts, so malformed legacy JSON cannot abort a whole search.
            for key in ("source_start_sec", "source_duration_sec", "source_end_sec"):
                expr = f"metadata->>'{key}'"
                clauses.append(
                    f"(CASE WHEN length({expr}) <= 64 AND "
                    f"{expr} ~ '^[0-9]+([.][0-9]+)?([eE][+-]?[0-9]{{1,3}})?$' "
                    f"THEN ({expr})::numeric ELSE NULL END) <= %(f_before_sec)s"
                )

        return (" AND ".join(clauses) or "TRUE"), params

    @staticmethod
    def _row_to_hit(row: dict) -> SeedHit:
        """Convert database row to SeedHit."""
        meta = _ensure_dict(row.get("metadata"))
        filt = _ensure_dict(row.get("filters"))
        level = int(row.get("level", 2))
        # Prefer explicit column, fall back to JSONB for old rows
        owner = row.get("owner_space") or filt.get("owner_space", "")
        node_id = row.get("node_id")
        hit_metadata: dict[str, Any] = vector_hit_metadata(meta, level, row.get("text"))
        hit_metadata.pop("_embedding", None)
        if node_id is not None:
            hit_metadata["node_id"] = str(node_id)
        # M3 forward-channel: the M3 driver stamps
        # ``extracted_node_id`` / ``video_id`` / ``clip_id`` /
        # ``before_clip`` into the metadata JSONB so the
        # ``GraphService`` VectorIndex routing path can recover the
        # originating graph node without an extra lookup. Surface
        # them here so consumers (the GraphService adapter, the
        # legacy JSONL ``EpisodicSearcher``) see them on
        # ``SeedHit.metadata`` without re-querying.
        for key in ("extracted_node_id", "video_id", "clip_id", "before_clip",
                    "source_start_sec", "source_duration_sec", "source_end_sec",
                    "speech_transcript"):
            if key in meta and meta[key] is not None:
                hit_metadata[key] = meta[key]
        return SeedHit(
            uri=row["uri"],
            score=float(row.get("score", 0)),
            level=level,
            parent_uri=meta.get("parent_uri"),
            context_type=meta.get("context_type", ""),
            category=meta.get("category", ""),
            owner_space=owner,
            abstract=meta.get("abstract", (row.get("text") or "")[:200]),
            has_overview=meta.get("has_overview", False),
            has_content=meta.get("has_content", False),
            active_count=meta.get("active_count", 0),
            updated_at=meta.get("updated_at"),
            metadata=hit_metadata,
        )

    def delete_account_data(self, account_id: str) -> int:
        """Delete all index records for an account.

        Args:
            account_id: Account ID to delete

        Returns:
            Count of deleted records
        """
        with before_persistent_write():
            if index_scope({"account_id": account_id}).scope_mode == "strict":
                raise PermissionError("account deletion requires a tenant administrator or worker")
        with self._connection_transaction() as conn:
            bind_index_scope(conn, {"account_id": account_id})
            with conn.cursor() as cur:
                cur.execute(
                    f"DELETE FROM {self._table_name} WHERE account_id = %(account_id)s",
                    {"account_id": account_id}
                )
                return cur.rowcount

    def count(self, filters: dict[str, Any] | None = None) -> int:
        """Count index records, optionally constrained by filters."""
        filters = dict(filters or {})
        filters["account_id"] = active_account(filters.get("account_id", ""))
        where_sql, params = self._build_where(filters)
        conn = self._get_connection()
        try:
            bind_index_scope(conn, filters)
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM {self._table_name} WHERE {where_sql}", params)
                row = cur.fetchone()
                return int(row[0] if row else 0)
        finally:
            self._return_connection(conn)

    def delete_by_owner_space(
        self, account_id: str, owner_space: str
    ) -> int:
        """Delete all records matching account_id + owner_space.

        Args:
            account_id: Account ID to filter
            owner_space: Owner space in colon format "user:{id}" or "agent:{id}"

        Returns:
            Count of deleted records
        """
        with self._connection_transaction() as conn:
            bind_index_scope(conn, {"account_id": account_id, "owner_space": owner_space})
            with conn.cursor() as cur:
                cur.execute(
                    f"DELETE FROM {self._table_name} "
                    "WHERE account_id = %(account_id)s "
                    "  AND owner_space = %(owner_space)s",
                    {"account_id": account_id, "owner_space": owner_space}
                )
                return cur.rowcount

    def close(self) -> None:
        """Close owned connections, leaving a shared pool to its owner."""
        if getattr(self, "_shared_pool", None) is not None:
            if getattr(self, "_owns_shared_pool", False):
                self._shared_pool.close_all()
            return
        for conn in getattr(self, "_pool", []):
            if conn.closed == 0:
                conn.close()
        if hasattr(self, "_pool"):
            self._pool.clear()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False

    # Backward compatibility convenience method

    def search(self, query, embedder=None, top_k: int | None = None) -> list[SeedHit]:
        """Convenience method for backward compatibility with TypedQuery API."""
        if not isinstance(query, TypedQuery):
            raise TypeError(f"Expected TypedQuery, got {type(query)}")

        filters: dict[str, Any] = {}
        if query.account_id:
            filters["account_id"] = query.account_id
        if query.owner_space:
            filters["owner_space"] = query.owner_space
        if query.context_type:
            filters["context_type"] = query.context_type
        if query.categories:
            filters["category"] = query.categories
        if query.resource_type:
            filters["resource_type"] = query.resource_type

        if embedder:
            vectors = embedder.embed_texts([query.text])
            query_vector = vectors[0]
        else:
            import hashlib
            seed = int(hashlib.md5(query.text.encode()).hexdigest(), 16)
            query_vector = []
            for i in range(self._dimension):
                seed = (1103515245 * seed + 12345) & 0x7fffffff
                value = (seed / 0x7fffffff) * 2 - 1
                query_vector.append(value)

        return self.search_by_vector(
            query_vector=query_vector,
            filters=filters,
            top_k=top_k or query.top_k,
        )
