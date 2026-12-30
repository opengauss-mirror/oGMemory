# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""PostgreSQL-backed RelationStore implementation.

Stores relation edges in the ``relation_edges`` table instead of
per-node .relations.json files.
"""

from __future__ import annotations

import json
import logging
import re

from commit.outbox_scope import record_persisted_event
from core.errors import AccessDeniedError, before_persistent_write
from core.models import RelationEdge, RelationNeighbor, RequestContext
from fs.access_control import check_uri_access
from fs.sql_adapter.pool import PoolAdapterMixin
from fs.sql_adapter.relation_endpoints import lock_relation_endpoints

try:
    import psycopg2

    _HAS_PSYCOPG2 = True
except ImportError:
    _HAS_PSYCOPG2 = False

logger = logging.getLogger(__name__)


_EDGE_ORDER = "re.weight DESC, re.to_uri, re.relation_type"


def _read_pattern(ctx: RequestContext) -> str:
    """SQL parse_uri families with check_uri_access's relaxed owner policy."""
    from core.evidence import parse_evidence_uri

    paths = [r"resources(/*|/([A-Za-z0-9_-][A-Za-z0-9._-]*|[.]+[A-Za-z0-9_-][A-Za-z0-9._-]*|[.]{3,}))",
             "sessions/[^/]+/history(/*|/[^/]+)"]
    if ctx.session_id and "/" not in ctx.session_id:
        paths.append(f"sessions/{re.escape(ctx.session_id)}/(state([.]json)?|stage_results(/[0-9a-f]{{64}})?)")
    for space in ctx.visible_owner_spaces or (ctx.user_space_name(), ctx.agent_space_name()):
        kind, _, owner = space.partition(":")
        if kind not in ("user", "agent") or not owner or "/" in owner:
            continue
        prefix = f"{kind}s/{re.escape(owner)}/"
        paths.append(prefix + "memories(/*|/[^/]+(/*|/[^/]+))")
        if kind == "agent":
            paths.append(prefix + "skills(/*|/[^/]+|/(generated|imported)(/*|/[^/]+))")
        else:
            try:
                parse_evidence_uri(f"ctx://{ctx.account_id}/users/{owner}/evidence/sources")
            except ValueError:
                continue
            paths.append(prefix + "evidence/(sources|windows|sessions|lifecycle)(/[0-9a-f]{64})?/?")
    return f"^ctx://{re.escape(ctx.account_id)}/({'|'.join(paths)})$"


class SQLRelationStore(PoolAdapterMixin):

    """PostgreSQL implementation of RelationStore.

    Edges are stored as rows in ``relation_edges`` with a composite
    primary key ``(from_uri, to_uri, relation_type)`` for idempotent
    upsert.
    """

    migration_read_methods = frozenset({
        'get_edges', 'get_one_hop', 'get_relation_neighbors', 'get_relation_neighbors_many', 'get_traversal_neighbors'
    })

    def __init__(
        self,
        connection_string: str | None = None,
        pool_size: int = 5,
        pool=None,
        dialect: str = "postgresql",
        edge_projection_profile_id: str | None = None,
        edge_projection_representation: str = "relation-target-v2",
    ):
        if not _HAS_PSYCOPG2:
            from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn
            if infer_sql_driver_for_dialect_or_dsn(getattr(pool, "sql_dialect", dialect), getattr(pool, "_connection_string", connection_string)).name == "psycopg2":
                raise ImportError("psycopg2 is required for SQLRelationStore. Install with: pip install psycopg2-binary")
        self._init_pool(pool, connection_string, pool_size, dialect)
        self._ensure_table()
        self._edge_projection_profile_id = edge_projection_profile_id
        self._edge_projection_representation = edge_projection_representation

    _edge_projection_profile_id = None
    _edge_projection_representation = "relation-target-v2"

    # ------------------------------------------------------------------
    # Connection pool: PoolAdapterMixin provides the bounded standalone
    # pool; _create_connection uses this module's psycopg2 so unit tests
    # that patch it keep working.
    # ------------------------------------------------------------------

    def _create_connection(self):
        return psycopg2.connect(self._connection_string) if self.sql_dialect.driver_name == "psycopg2" else self.sql_dialect.driver.connect(self._connection_string)

    def _adapt_json(self, value):
        if self.sql_dialect.driver_name == "psycopg2":
            from psycopg2.extras import Json
            return Json(value)
        return self.sql_dialect.driver.adapt_json(value)

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def _ensure_table(self) -> None:
        from fs.sql_adapter.schema import ensure_schema, store_schema_error

        with self._schema_connection() as conn:
            try:
                ensure_schema(conn, self.sql_dialect)
            except Exception as exc:
                raise store_schema_error(exc, f"Failed to ensure schema: {exc}") from exc

    def _extract_account_id(self, uri: str) -> str:
        from fs.sql_adapter.sql_context_fs import parse_uri

        return parse_uri(uri)["account"]

    def _ensure_accessible(self, uri: str, ctx: RequestContext, *, capability=None) -> None:
        from fs.sql_adapter.sql_context_fs import parse_uri

        try:
            components = parse_uri(uri)
        except ValueError as exc:
            raise AccessDeniedError(uri, ctx.account_id, "Invalid URI format") from exc

        account_id = components["account"]
        if account_id != ctx.account_id:
            raise AccessDeniedError(
                uri,
                ctx.account_id,
                f"URI belongs to account '{account_id}'",
            )

        if capability == "read":
            if not check_uri_access(ctx, components):
                raise AccessDeniedError(uri, ctx.account_id, "owner_space mismatch")
            return

        owner_type = components.get("owner_type", "")
        owner_id = components.get("owner_id", "")

        # Sessions have no owner isolation
        if not owner_id or owner_type == "sessions":
            return

        owner_space = f"{owner_type.rstrip('s')}:{owner_id}"

        vos = ctx.visible_owner_spaces
        if vos:
            if owner_space not in vos:
                raise AccessDeniedError(
                    uri,
                    ctx.account_id,
                    f"owner_space '{owner_space}' not accessible",
                )
        else:
            # Strict fallback: only own user/agent space
            if owner_type == "users" and owner_id != ctx.user_id:
                raise AccessDeniedError(
                    uri,
                    ctx.account_id,
                    "owner_space mismatch",
                )
            if owner_type == "agents" and (not ctx.agent_id or owner_id != ctx.agent_id):
                raise AccessDeniedError(
                    uri,
                    ctx.account_id,
                    "owner_space mismatch",
                )

    # ------------------------------------------------------------------
    # RelationStore Protocol
    # ------------------------------------------------------------------

    def _parse_relations_json(self, relations_raw) -> list[RelationEdge]:
        """Parse relations JSON from context_nodes.relations column."""
        if not relations_raw:
            return []
        rel_list = json.loads(relations_raw) if isinstance(relations_raw, str) else relations_raw
        return [
            RelationEdge(
                from_uri=r["from_uri"],
                to_uri=r["to_uri"],
                relation_type=r["relation_type"],
                weight=r["weight"],
                reason=r["reason"],
            )
            for r in rel_list
        ]

    def _fallback_from_context_nodes(self, uri: str, ctx: RequestContext, *, limit=None) -> list[RelationEdge]:
        """Fallback: read relations from context_nodes.relations column.

        Used when relation_edges table has no data (write path hasn't synced).
        Owner_space access is enforced before reading.
        """
        # Re-validate owner_space before fallback query
        self._ensure_accessible(uri, ctx, capability="read")

        logger.warning(
            "relation_edges empty for uri=%s account=%s, falling back to context_nodes.relations",
            uri,
            ctx.account_id,
        )

        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                if limit is not None:
                    return self._legacy_neighbors(cur, uri, ctx, limit)
                cur.execute(
                    """
                    SELECT relations FROM context_nodes
                    WHERE uri = %s AND account_id = %s
                    """,
                    (uri, ctx.account_id),
                )
                row = cur.fetchone()
        except Exception as exc:
            logger.error(
                "Fallback query failed for uri=%s account=%s: %s",
                uri,
                ctx.account_id,
                exc,
            )
            raise
        finally:
            conn.rollback()
            self._return_connection(conn)

        if row is None:
            logger.info(
                "Fallback found no context_nodes row for uri=%s account=%s",
                uri,
                ctx.account_id,
            )
            return []

        edges = self._parse_relations_json(row[0])
        logger.info(
            "Fallback returned %d edges for uri=%s account=%s",
            len(edges),
            uri,
            ctx.account_id,
        )
        return edges

    def get_edges(self, uri: str, ctx: RequestContext) -> list[RelationEdge]:
        self._ensure_accessible(uri, ctx, capability="read")

        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT from_uri, to_uri, relation_type, weight, reason
                    FROM relation_edges
                    WHERE from_uri = %s AND account_id = %s
                    """,
                    (uri, ctx.account_id),
                )
                rows = cur.fetchall()
        finally:
            conn.rollback()  # Reset SET LOCAL for RLS
            self._return_connection(conn)

        # If relation_edges has data, use it (authoritative source)
        if rows:
            return [
                RelationEdge(
                    from_uri=r[0],
                    to_uri=r[1],
                    relation_type=r[2],
                    weight=float(r[3]),
                    reason=r[4] or "",
                )
                for r in rows
            ]

        # Fallback: read from context_nodes.relations column
        return self._fallback_from_context_nodes(uri, ctx)

    def get_traversal_neighbors(
        self, uri: str, ctx: RequestContext, *, limit: int = 128,
        embedding_profile: dict | None = None,
    ) -> list[dict]:
        """Read both orientations, limiting unique destinations before parallel edges.

        Endpoint authorization is still enforced on every returned relation;
        callers must hydrate current content through ContextReader as well.
        This is a read-only seam over the existing canonical relation table.
        With an embedding profile, match the experiment-33 collector's ordering:
        reject incompatible/stale projections and invalid weights BEFORE the
        unique-destination cap. Lifecycle/authorization remain hydration gates;
        moving those before the cap would be a different selection algorithm.
        """
        from core.uri_parser import strip_l2_suffix
        anchor = strip_l2_suffix(uri)
        self._ensure_accessible(anchor, ctx, capability="read")
        if not 1 <= limit <= 128:
            raise ValueError("Traversal destination limit must be between 1 and 128")
        projection_gate = ""
        params = (anchor, ctx.account_id, anchor, anchor)
        if embedding_profile is not None:
            identity = {key: embedding_profile.get(profile_key) for key, profile_key in (
                ("embedding_profile", "profile_id"), ("model", "model"),
                ("dimension", "dimension"), ("representation_version", "representation_version"))
                if embedding_profile.get(profile_key) is not None}
            # JSON comparisons deliberately avoid casts of untrusted projection
            # values. CASE keeps malformed/non-array vectors from making SQL fail.
            projection_gate = """
                           AND re.weight >= 0 AND re.weight < 'Infinity'::double precision
                           AND re.edge_projection @> %s::jsonb
                           AND re.edge_projection->'source_revision' = s.version::text::jsonb
                           AND re.edge_projection->'target_revision' = t.version::text::jsonb
                           AND jsonb_typeof(re.edge_projection->'vector') = 'array'
                           AND re.edge_projection->'dimension' = (
                               CASE WHEN jsonb_typeof(re.edge_projection->'vector') = 'array'
                                    THEN jsonb_array_length(re.edge_projection->'vector') ELSE -1 END)::text::jsonb
            """
            if self.sql_dialect.driver_name != "psycopg2":
                vec = "JSON_EXTRACT(re.edge_projection, '$.vector')"
                projection_gate = (
                    f" AND re.weight >= 0 AND {self.sql_dialect.finite_weight_condition('re.weight')} AND {self.sql_dialect.json_contains('re.edge_projection', '%s')}"
                    " AND JSON_EXTRACT(re.edge_projection, '$.source_revision') = CAST(s.version AS JSON)"
                    " AND JSON_EXTRACT(re.edge_projection, '$.target_revision') = CAST(t.version AS JSON)"
                    f" AND {self.sql_dialect.json_is_array_sql(vec)} AND JSON_EXTRACT(re.edge_projection, '$.dimension') = CAST(CASE WHEN {self.sql_dialect.json_is_array_sql(vec)} THEN {self.sql_dialect.json_array_length_sql(vec)} ELSE -1 END AS JSON)"
                )
            params += (json.dumps(identity, sort_keys=True),)
        params += (limit,)
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    WITH adjacent AS (
                        SELECT re.*,
                               CASE WHEN re.from_uri = %s THEN re.to_uri
                                    ELSE re.from_uri END AS destination
                          FROM relation_edges re
                          JOIN context_nodes s ON s.uri=re.from_uri AND s.account_id=re.account_id
                          JOIN context_nodes t ON t.uri=re.to_uri AND t.account_id=re.account_id
                         WHERE re.account_id=%s AND (re.from_uri=%s OR re.to_uri=%s)
                           AND lower(re.relation_type) NOT IN ('supersedes','conflict_alert')
                           {projection_gate}
                    ), destinations AS (
                        SELECT destination, max(weight) AS weight FROM adjacent
                         GROUP BY destination ORDER BY weight DESC, destination LIMIT %s
                    )
                    SELECT a.from_uri,a.to_uri,a.relation_type,a.weight,a.edge_projection,
                           s.version,t.version
                      FROM adjacent a JOIN destinations d USING (destination)
                      JOIN context_nodes s ON s.uri=a.from_uri AND s.account_id=a.account_id
                      JOIN context_nodes t ON t.uri=a.to_uri AND t.account_id=a.account_id
                     ORDER BY d.weight DESC,d.destination,a.relation_type,a.from_uri,a.to_uri
                    """, params,
                )
                rows = cur.fetchall()
        finally:
            conn.rollback()
            self._return_connection(conn)
        result = []
        for source, target, relation, weight, projection, source_rev, target_rev in rows:
            try:
                self._ensure_accessible(source, ctx, capability="read")
                self._ensure_accessible(target, ctx, capability="read")
            except AccessDeniedError:
                continue
            result.append(dict(source_uri=source, target_uri=target, relation_type=relation,
                weight=float(weight), edge_projection=projection if isinstance(projection, dict)
                else json.loads(projection) if projection else None,
                source_revision=int(source_rev), target_revision=int(target_rev)))
        return result

    def get_relation_neighbors(
        self,
        uri: str,
        ctx: RequestContext,
        *,
        limit: int = 10,
        min_weight: float = 0.0,
    ) -> list[RelationNeighbor]:
        """Return canonical SQL relations with target and projection metadata."""
        from core.uri_parser import strip_l2_suffix

        groups = self.get_relation_neighbors_many([uri], ctx, limit=limit, min_weight=min_weight)
        return groups[strip_l2_suffix(uri)]

    def get_relation_neighbors_many(
        self, uris: list[str], ctx: RequestContext, *, limit: int = 10, min_weight: float = 0.0,
    ) -> dict[str, list[RelationNeighbor]]:
        """Apply the scalar edge order and cap separately to each anchor."""
        from core.uri_parser import strip_l2_suffix

        groups: dict[str, list[RelationNeighbor]] = {}
        for uri in uris:
            self._ensure_accessible(uri, ctx, capability="read")
            groups[strip_l2_suffix(uri)] = []
        if not groups or limit <= 0:
            return groups
        clause, params = self.sql_dialect.in_clause("re.from_uri", list(groups))
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT from_uri, uri, abstract, overview, category, relation_type, weight,
                           reason, edge_projection, source_rev, target_rev FROM (
                    SELECT re.from_uri, target.uri, target.abstract, target.overview,
                           target.category, re.relation_type, re.weight, re.reason,
                           re.edge_projection, source.version AS source_rev, target.version AS target_rev,
                           ROW_NUMBER() OVER (PARTITION BY re.from_uri ORDER BY {_EDGE_ORDER}) AS rn
                      FROM relation_edges re
                      JOIN context_nodes source ON source.uri = re.from_uri AND source.account_id = re.account_id
                      JOIN context_nodes target ON target.uri = re.to_uri AND target.account_id = re.account_id
                           AND target.status = 'ACTIVE'
                     WHERE re.account_id = %s AND ({clause}) AND re.weight >= %s
                       AND {self._read_filter()}
                    ) ranked WHERE rn <= %s ORDER BY from_uri, rn
                    """,
                    (ctx.account_id, *params, min_weight, _read_pattern(ctx), limit),
                )
                rows = cur.fetchall()
        finally:
            conn.rollback()
            self._return_connection(conn)
        for source, target, *fields in rows:
            if len(groups[source]) < limit and self._can_read(target, ctx):
                groups[source].append(self._decode_neighbor_row(target, *fields))
        return groups

    @staticmethod
    def _decode_neighbor_row(
        target_uri, abstract, overview, category, relation_type, weight,
        reason, projection, source_revision, target_revision,
    ) -> RelationNeighbor:
        edge_projection: dict | None
        if isinstance(projection, dict):
            edge_projection = projection
        else:
            edge_projection = json.loads(projection) if projection else None
        return RelationNeighbor(
            uri=target_uri,
            abstract=abstract or "",
            overview=overview or "",
            category=category or "",
            relation_type=relation_type,
            weight=float(weight),
            reason=reason or "",
            edge_projection=edge_projection,
            source_revision=int(source_revision),
            target_revision=int(target_revision),
        )

    def _enqueue_edge_projection(self, cur, edge: RelationEdge, ctx: RequestContext) -> tuple[str, str] | None:
        """Queue in the canonical edge transaction, using portable SQL.

        Caller locks all endpoints first. Lock/update the job before writing
        its relation row, matching the node-update trigger and projector.
        """
        from providers.relation_store.projection_identity import canonical_edge_id
        edge_id = canonical_edge_id(ctx.account_id, edge.from_uri, edge.to_uri, edge.relation_type)
        concat_sql = self.sql_dialect.concat_lines("t.abstract", "t.overview", "t.content")
        batch_key_sql = self.sql_dialect.active_graph_projection_batch_key_sql()
        retry_at_sql = self.sql_dialect.fixed_interval_ahead(30, "seconds")
        cur.execute(f"""SELECT s.version, t.version, {concat_sql}
                       FROM context_nodes s JOIN context_nodes t ON t.account_id=s.account_id
                       WHERE s.account_id=%s AND s.uri=%s AND t.uri=%s""",
                    (ctx.account_id, edge.from_uri, edge.to_uri))
        endpoints = cur.fetchone()
        if endpoints is None:
            raise ValueError("Cannot project an edge with missing endpoints")
        source_rev, target_rev, target_text = endpoints
        signature = (edge.reason or "", target_text or "", source_rev, target_rev, self._edge_projection_representation,
                     self._edge_projection_profile_id)
        cur.execute("""SELECT reason,target_text,source_revision,target_revision,
                              representation_version,embedding_profile
                       FROM edge_projection_jobs WHERE account_id=%s AND edge_id=%s FOR UPDATE""",
                    (ctx.account_id, edge_id))
        old = cur.fetchone()
        changed = old is None or (old[0] or "", old[1] or "", *old[2:]) != signature
        if old is None:
            cur.execute(f"""INSERT INTO edge_projection_jobs
                (account_id,edge_id,source_uri,target_uri,relation_type,reason,target_text,
                 source_revision,target_revision,representation_version,embedding_profile,
                 mutation_batch_key,next_retry_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                    {batch_key_sql},
                    CASE WHEN {batch_key_sql} IS NOT NULL
                         THEN {retry_at_sql} ELSE NULL END)""",
                (ctx.account_id,edge_id,edge.from_uri,edge.to_uri,edge.relation_type,*signature))
        elif changed:
            cur.execute(f"""UPDATE edge_projection_jobs SET reason=%s,target_text=%s,
                source_revision=%s,target_revision=%s,representation_version=%s,embedding_profile=%s,
                next_retry_at=CASE
                    WHEN status='PENDING' AND next_retry_at IS NOT NULL THEN next_retry_at
                    WHEN {batch_key_sql} IS NULL THEN NULL
                    ELSE {retry_at_sql}
                END,
                status='PENDING',last_error=NULL,
                mutation_batch_key={batch_key_sql},
                claim_token=NULL,updated_at=NOW()
                WHERE account_id=%s AND edge_id=%s""", (*signature,ctx.account_id,edge_id))
        self.sql_dialect.upsert_relation_edge(cur, (
            edge.from_uri,edge.to_uri,edge.relation_type,edge.weight,edge.reason,ctx.account_id))
        cur.execute("""UPDATE relation_edges SET projection_edge_id=%s,
            edge_projection=CASE WHEN %s THEN NULL ELSE edge_projection END
            WHERE account_id=%s AND from_uri=%s AND to_uri=%s AND relation_type=%s""",
            (edge_id,changed,ctx.account_id,edge.from_uri,edge.to_uri,edge.relation_type))
        if changed:
            from uuid import uuid4
            # Reuse the existing durable outbox/notification lifecycle. Insert
            # in this transaction: a committed edge can never lose its wakeup.
            event_id = str(uuid4())
            cur.execute("""INSERT INTO outbox_events
                (event_id,event_type,uri,account_id,payload,status,retry_count)
                VALUES (%s,'PROJECT_GRAPH',%s,%s,%s,'PENDING',0)""",
                (event_id,edge.from_uri,ctx.account_id,self._adapt_json({"edge_id":edge_id})))
            self.sql_dialect.notify_outbox(cur,"ogmem_outbox",json.dumps(
                dict(event_id=event_id,account_id=ctx.account_id,event_type="PROJECT_GRAPH")))
            return edge.from_uri, event_id
        return None

    def upsert_edges(self, edges: list[RelationEdge], ctx: RequestContext) -> None:
        if not edges:
            return

        with before_persistent_write():
            for edge in edges:
                self._ensure_accessible(edge.from_uri, ctx)
                if self._edge_projection_profile_id:
                    self._ensure_accessible(edge.to_uri, ctx)

        events = []
        with self._connection_transaction() as conn:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                uris = {uri for edge in edges for uri in (edge.from_uri, edge.to_uri)}
                locked_count = lock_relation_endpoints(cur, ctx.account_id, uris, dialect=self.sql_dialect)
                if self._edge_projection_profile_id and locked_count != len(uris):
                    raise ValueError("Cannot project an edge with missing endpoints")
                for edge in sorted(edges, key=lambda e:(e.from_uri,e.to_uri,e.relation_type)):
                    params = (
                        edge.from_uri,
                        edge.to_uri,
                        edge.relation_type,
                        edge.weight,
                        edge.reason,
                        ctx.account_id,
                    )
                    if self._edge_projection_profile_id:
                        event = self._enqueue_edge_projection(cur, edge, ctx)
                        if event is not None:
                            events.append(event)
                    else:
                        self.sql_dialect.upsert_relation_edge(cur, params)
        for node_uri, event_id in events:
            record_persisted_event(node_uri, event_id)

    def _read_filter(self):
        return "REGEXP_LIKE(re.to_uri, %s, 'c')" if self.sql_dialect.name == "mysql" else "re.to_uri ~ %s"

    def _legacy_neighbors(self, cur, uri, ctx, limit) -> list[RelationEdge]:
        if self.sql_dialect.name == "mysql":
            text_type = "TEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin"
            fields = ", ".join(f"{k} {'DOUBLE' if k == 'weight' else text_type} PATH '$.{k}'"
                               for k in ("from_uri", "to_uri", "relation_type", "weight", "reason"))
            expand = f"JSON_TABLE(n.relations, '$[*]' COLUMNS ({fields})) j"
            columns = "j.*"
        else:
            expand = "jsonb_array_elements(n.relations) AS j(item)"
            columns = """item->>'from_uri' AS from_uri, item->>'to_uri' AS to_uri,
                         item->>'relation_type' AS relation_type, (item->>'weight')::float8 AS weight,
                         item->>'reason' AS reason"""
        read_filter = self._read_filter()
        pattern = _read_pattern(ctx)
        cur.execute(f"""
            WITH authoritative AS (
                SELECT from_uri, to_uri, relation_type, weight, COALESCE(reason, '') AS reason
                  FROM relation_edges re
                 WHERE from_uri = %s AND account_id = %s
                   AND EXISTS (SELECT 1 FROM context_nodes t WHERE t.uri = re.to_uri
                               AND t.account_id = re.account_id AND t.status = 'ACTIVE')
                   AND {read_filter}
            ), legacy AS (
                SELECT n.account_id, {columns} FROM context_nodes n CROSS JOIN {expand}
                 WHERE n.uri = %s AND n.account_id = %s AND NOT EXISTS (
                    SELECT 1 FROM relation_edges r WHERE r.account_id = n.account_id AND r.from_uri = n.uri)
            ), ranked AS (
                SELECT re.from_uri, re.to_uri, re.relation_type, re.weight, COALESCE(re.reason, '') AS reason,
                       ROW_NUMBER() OVER (PARTITION BY re.to_uri, re.relation_type
                                          ORDER BY re.weight DESC) AS rn
                  FROM legacy re JOIN context_nodes t ON t.account_id = re.account_id AND t.uri = re.to_uri
                 WHERE re.from_uri = %s AND t.status = 'ACTIVE' AND {read_filter}
            ), combined AS (
                SELECT from_uri, to_uri, relation_type, weight, reason FROM authoritative
                UNION ALL
                SELECT from_uri, to_uri, relation_type, weight, reason FROM ranked WHERE rn = 1
            )
            SELECT from_uri, to_uri, relation_type, weight, reason FROM combined re
             ORDER BY {_EDGE_ORDER} LIMIT %s
        """, (uri, ctx.account_id, pattern, uri, ctx.account_id, uri, pattern, limit))
        return [RelationEdge(*row) for row in cur.fetchall()]

    def _can_read(self, uri: str, ctx: RequestContext) -> bool:
        try:
            self._ensure_accessible(uri, ctx, capability="read")
            return True
        except AccessDeniedError:
            return False

    def get_one_hop(self, uri: str, ctx: RequestContext, limit: int = 3) -> list[RelationEdge]:
        self._ensure_accessible(uri, ctx, capability="read")
        if limit <= 0:
            return []
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT from_uri, to_uri, relation_type, weight, reason
                    FROM relation_edges re
                    WHERE from_uri = %s AND account_id = %s
                      AND EXISTS (SELECT 1 FROM context_nodes t WHERE t.uri = re.to_uri
                                  AND t.account_id = re.account_id AND t.status = 'ACTIVE')
                      AND {self._read_filter()}
                    ORDER BY {_EDGE_ORDER}
                    LIMIT %s
                    """,
                    (uri, ctx.account_id, _read_pattern(ctx), limit),
                )
                rows = cur.fetchall()
        finally:
            conn.rollback()  # Reset SET LOCAL for RLS
            self._return_connection(conn)

        if rows:
            return [
                RelationEdge(
                    from_uri=r[0],
                    to_uri=r[1],
                    relation_type=r[2],
                    weight=float(r[3]),
                    reason=r[4] or "",
                )
                for r in rows if self._can_read(r[1], ctx)
            ]

        edges = self._fallback_from_context_nodes(uri, ctx, limit=limit)
        return [edge for edge in edges if self._can_read(edge.to_uri, ctx)]
