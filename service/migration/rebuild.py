"""Rebuild persistent projections without an LLM or a business worker."""

from __future__ import annotations

import json
import math
import threading
from contextlib import nullcontext
from itertools import islice

from core.lexical import lexical_record_from_index_record
from core.models import RelationEdge, RequestContext, Role
from index.embedding_metadata import augment_with_embeddings
from index.index_record_builder import (
    build_agfs_lexical_records,
    build_directory_index_records,
    build_index_records,
    set_shared_projection,
)
from providers.tenant_index import lexical_rebuild_scope
from service.migration.maintenance import ResourceClosePending
from service.migration.package import PackageError
from service.migration.records import archive_uri, identity, node_object


def validate_target_model(cfg, model_dimension):
    if model_dimension is None:
        return
    index_dimension = cfg.to_provider_config().embedding_dimension
    if model_dimension != index_dimension:
        raise PackageError(
            f"target embedding dimension {model_dimension} differs from "
            f"configured vector index dimension {index_dimension}; "
            "align the target model and index configuration before importing"
        )


def _sql_relation_endpoint(inv, uri, *, node_only=False):
    row = inv.db.execute(
        "SELECT kind,body FROM records WHERE kind IN ('nodes','archives') AND key=?",
        (uri.rstrip("/"),),
    ).fetchone()
    if row is None or (node_only and row[0] != "nodes"):
        raise PackageError("SQL graph projection requires node endpoints")
    record = json.loads(row[1])
    canonical = record["uri"] if row[0] == "nodes" else archive_uri(record)
    if uri != canonical:
        raise PackageError(
            f"SQL relation endpoint must exactly match stored URI: {uri} != {canonical}"
        )
    return record


def graph_endpoint_owners(inv, relation):
    return [
        _sql_relation_endpoint(inv, relation[key], node_only=True)["owner_space"]
        for key in ("from_uri", "to_uri")
    ]


def validate_relation_endpoints(cfg, inv):
    node_only = getattr(cfg, "graph_backend", None) == "sql"
    if node_only or cfg.storage_backend == "sql":
        for relation in inv.records("relations"):
            for key in ("from_uri", "to_uri"):
                _sql_relation_endpoint(inv, relation[key], node_only=node_only)


def uses_sql_node_storage(cfg) -> bool:
    return getattr(cfg, "storage_backend", None) == "sql" or bool(getattr(cfg, "shared_spaces_enabled", False))


def records_for_node(r, *, leaf_builder=build_index_records, sql_storage: bool = False):
    if r["status"] != "ACTIVE" or r["metadata"].get("indexing_disabled") is True:
        return []
    node = node_object(r, sql_storage=sql_storage)
    if node.uri.endswith("/"):
        return [record for record in build_directory_index_records(node, r['account_id']) if record.text]
    records = leaf_builder(node)
    if node.owner_space.startswith('space:'):
        for record in records:
            set_shared_projection(record, node.owner_space.removeprefix('space:'), node.uri, r['status'], r['version'])
    return records


def lexical_records(cfg, inv, scope=None):
    builder = build_agfs_lexical_records if cfg.agfs_retrieval_enabled else build_index_records
    sql_storage = uses_sql_node_storage(cfg)
    for node in inv.records("nodes", scope=scope):
        for record in records_for_node(node, leaf_builder=builder, sql_storage=sql_storage):
            yield lexical_record_from_index_record(record)


def validate_lexical_records(cfg, inv):
    if getattr(cfg, "retrieval_lexical_provider", None) != "opengauss_native":
        return
    from core.sql_payload import validate_sql_strings
    from providers.lexical_index.sql_index import DEFAULT_MAX_DOCUMENT_CHARS

    options = getattr(cfg, "retrieval_lexical_options", {})
    limit = int(options.get("max_document_chars", DEFAULT_MAX_DOCUMENT_CHARS))
    for record in lexical_records(cfg, inv):
        try:
            validate_sql_strings([
                record.id, record.uri, record.account_id, record.owner_space, record.text[:limit],
                record.metadata.get("context_type"), record.metadata.get("category"),
            ])
        except ValueError as exc:
            raise PackageError(f"SQL lexical projection: {exc}") from exc


def batches(iterator, size=64):
    iterator = iter(iterator)
    while batch := list(islice(iterator, size)):
        yield batch


def validate_vector_target(vector, *, include_embedding=True):
    check = getattr(vector, 'check_migration_target', None)
    if not callable(check):
        raise PackageError('vector backend does not support persistent migration')
    try:
        if include_embedding:
            check(empty=False)
        else:
            check(empty=False, include_embedding=False)
    except ValueError as exc:
        raise PackageError(str(exc)) from exc


def validate_vector_records(vector, embedder, dimension, inv, *, sql_storage: bool = False):
    validate = getattr(vector, 'validate_records', None)
    if not callable(validate):
        return
    records = (record for node in inv.records('nodes') for record in records_for_node(node, sql_storage=sql_storage))
    for batch in batches(records):
        values = augment_with_embeddings(batch, ([0.0] * dimension for _ in batch), embedder)
        try:
            validate(values)
        except ValueError as exc:
            raise PackageError(str(exc)) from exc


class Rebuilder:
    def __init__(self, cfg, *, defer_close=None, graph_commit_scope=nullcontext):
        self._graph_commit_scope = graph_commit_scope
        self._defer_close = defer_close
        self._close_lock = threading.Lock()
        self.cfg = cfg
        self.provider = cfg.to_provider_config()
        self.vector = None
        self.embedder = None
        self.lexical = None
        self.pool = None
        try:
            if cfg.retrieval_uses_lexical_projection:
                from providers.lexical_index import create_lexical_index

                from core.lexical import MigrationLexicalVerifier
                self.lexical = create_lexical_index(cfg)
                if (not isinstance(self.lexical, MigrationLexicalVerifier) or not callable(self.lexical.matches_scope)
                        or not callable(self.lexical.migration_record_count)):
                    raise PackageError("lexical provider does not support migration content verification")
            if not getattr(cfg, "agfs_retrieval_enabled", False):
                self.vector = self.provider.create_vector_index()
        except Exception:
            self.close()
            raise

    def check_empty(self):
        check = getattr(self.vector, "check_migration_target", None)
        if not callable(check):
            raise PackageError("vector backend does not support persistent migration")
        try:
            check()
        except ValueError as exc:
            raise PackageError(str(exc)) from exc
        if self.lexical is not None and self.lexical.migration_record_count() != 0:
            raise PackageError("target lexical index is not empty")

    def close(self):
        try:
            self._release_resources()
        except ResourceClosePending as pending:
            if self._defer_close is not None:
                self._defer_close(self._release_resources, pending)
            raise

    def _release_resources(self):
        # ExitStack unwinding and a participant retry may run concurrently.
        with self._close_lock:
            for name in ('lexical', 'vector', 'embedder', 'pool'):
                obj = getattr(self, name)
                if obj is None:
                    continue
                try:
                    release = (obj.close_all if name == 'pool' else
                               getattr(obj, 'release_for_migration', None) or getattr(obj, 'close', None))
                    finished = release() if callable(release) else None
                except Exception:
                    # Backend errors may include credentials; only report the component.
                    raise ResourceClosePending(name) from None
                if finished is False:
                    raise ResourceClosePending(name)
                setattr(self, name, None)

    def _embed(self, texts):
        vectors = self.embedder.embed_texts(texts)
        if len(vectors) != len(texts) or any(
            len(v) != self.provider.embedding_dimension or not all(math.isfinite(x) for x in v)
            for v in vectors
        ):
            raise PackageError("embedding output count/dimension is invalid")
        return vectors

    def validate_records(self, inv):
        if self.vector is None:
            return
        if self.embedder is None:
            self.embedder = self.provider.create_embedder()
        validate_vector_records(self.vector, self.embedder, self.provider.embedding_dimension, inv,
                                sql_storage=uses_sql_node_storage(self.cfg))

    def probe(self):
        if self.embedder is None:
            self.embedder = self.provider.create_embedder()
        self._embed(["migration validation"])

    def _records(self, inv, scope=None, *, changed=None):
        nodes = inv.records("nodes", scope=scope) if changed is None else changed()
        for r in nodes:
            yield from records_for_node(r, sql_storage=uses_sql_node_storage(self.cfg))

    def validate_existing(self):
        """A merge preserves existing vectors, so their model identity must match."""
        if self.vector is None:
            return
        self.probe()
        model = getattr(self.embedder, "model", None)
        iterate = getattr(self.vector, "iter_recovery_records", self.vector.iter_records)
        for record in iterate():
            meta = record.metadata
            if (not isinstance(model, str) or not model
                    or meta.get("embedding_dimension") != self.provider.embedding_dimension
                    or meta.get("embedding_model") != model
                    or len(meta.get("_embedding", [])) != self.provider.embedding_dimension):
                raise PackageError("existing vectors do not match the target embedding model")

    def rebuild(self, inv, progress, *, changed=None):
        count = 0
        if self.vector is None:
            progress(phase="reindexing", index_records=0)
        else:
            records = self._records(inv, changed=changed)
            for batch in batches(records):
                vectors = self._embed([r.text for r in batch])
                self.vector.upsert(augment_with_embeddings(batch, vectors, self.embedder))
                count += len(batch)
                progress(phase="reindexing", index_records=count)
        if self.lexical is not None:
            for account, owner in self._lexical_scopes(inv):
                with lexical_rebuild_scope(self.lexical, account, owner) as rebuild_id:
                    success = self.lexical.replace_scopes(
                        rebuild_id=rebuild_id,
                        account_id=account,
                        owner_spaces=[owner],
                        records=lexical_records(self.cfg, inv, (account, owner)),
                    )
                    if not success:
                        raise PackageError("lexical rebuild was not published")
        if self.vector is not None and self.cfg.graph_backend == "sql":
            self._graph(inv)
        return count

    def _graph(self, inv):
        from fs.sql_adapter.pool import SharedConnectionPool
        from providers.relation_store.sql_projection import SQLEdgeProjectionStore
        from providers.relation_store.sql_relation_store import SQLRelationStore

        self.pool = SharedConnectionPool(
            self.cfg.sql_connection_string, dialect=self.cfg.sql_dialect or "auto", pool_size=2
        )
        store = SQLRelationStore(
            pool=self.pool,
            edge_projection_profile_id=self.cfg.graph_edge_embedding_profile,
            edge_projection_representation=self.cfg.graph_projection_representation,
        )
        projector = SQLEdgeProjectionStore(pool=self.pool)

        def guarded_write(write):
            def run(*args, **kwargs):
                with self._graph_commit_scope():
                    return write(*args, **kwargs)
            return run

        for name in ('claim_pending', 'put_many', 'mark_failed'):
            setattr(projector, name, guarded_write(getattr(projector, name)))
        profile = dict(
            profile_id=self.cfg.graph_edge_embedding_profile,
            model=getattr(self.embedder, "model", type(self.embedder).__name__),
            dimension=self.provider.embedding_dimension,
            representation_version=self.cfg.graph_projection_representation,
        )
        from providers.relation_store.projection_identity import FACTORIZED_REPRESENTATION_VERSION

        if self.cfg.graph_projection_representation == FACTORIZED_REPRESENTATION_VERSION:
            profile.update(
                max_input_chars=self.cfg.embedding_max_input_chars,
                multimodal=self.cfg.embedding_multimodal,
            )
        accounts = set()
        for r in inv.records("relations"):
            account, parts = identity(r["from_uri"])
            accounts.add(account)
            owners = graph_endpoint_owners(inv, r)
            ctx = RequestContext(
                account_id=account,
                user_id=parts[1] if parts[0] == "users" else "",
                agent_id=parts[1] if parts[0] == "agents" else "",
                session_id="",
                trace_id="migration",
                role=Role.ROOT,
                visible_owner_spaces=tuple(dict.fromkeys(owners)),
            )
            with self._graph_commit_scope():
                store.upsert_edges([RelationEdge(**r)], ctx)
        for account in accounts:
            while projector.drain_sync(account, self.embedder, profile):
                pass
        from fs.sql_adapter.pool import pooled_sql_transaction

        with self._graph_commit_scope(), pooled_sql_transaction(
            self.pool.get_connection, self.pool.return_connection, self.pool.discard_connection,
        ) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM edge_projection_jobs WHERE status<>'COMPLETE' LIMIT 1")
                if cur.fetchone():
                    raise PackageError("relation projection rebuild incomplete")
                for account in accounts:
                    cur.execute("SELECT set_config('app.account_id', %s, true)", (account,))
                    cur.execute(
                        "UPDATE outbox_events SET status='DONE' WHERE event_type='PROJECT_GRAPH' AND account_id=%s",
                        (account,),
                    )

    @staticmethod
    def _lexical_scopes(inv):
        return inv.db.execute(
            "SELECT DISTINCT json_extract(body,'$.account_id'), "
            "json_extract(body,'$.owner_space') FROM records WHERE kind='nodes'"
        )

    def verify(self, inv):
        if self.vector is not None:
            verify_vector_inventory(self.vector, inv)
        if self.lexical is not None:
            for account, owner in self._lexical_scopes(inv):
                records = lexical_records(self.cfg, inv, (account, owner))
                if not self.lexical.matches_scope(account, owner, records):
                    raise PackageError("persistent lexical projection differs from canonical data")
            if self.lexical.migration_record_count() != sum(1 for _ in lexical_records(self.cfg, inv)):
                raise PackageError("persistent lexical projection contains an unexpected record count")


class VectorProjectionMismatch(PackageError):
    """The persisted vector projection differs from canonical content."""


class TargetVectorProjectionMismatch(VectorProjectionMismatch):
    """Existing target projections must be fixed before retrying preflight."""

    hint = ('目标向量索引与正文数据不一致。请检查目标的索引任务：'
            '若仍在构建，等待完成后重新预检；若已完成仍报错，修复目标向量索引后重新预检。')


def verify_target_vector_inventory(vector, inv, *, include_embedding=True):
    try:
        verify_vector_inventory(vector, inv, include_embedding=include_embedding)
    except VectorProjectionMismatch as exc:
        raise TargetVectorProjectionMismatch(str(exc)) from exc


def verify_vector_inventory(vector, inv, *, include_embedding=True):
    """Read-only canonical projection check shared by preflight and acceptance."""
    expected = 0
    for node in inv.records('nodes'):
        expected += verify_node_projection(vector, node, include_embedding=include_embedding)
    count = getattr(vector, "migration_record_count", vector.count)
    if count() != expected:
        raise VectorProjectionMismatch('index record count differs from canonical data; '
                                       'wait for indexing or repair the target index before importing')


def verify_node_projection(vector, node, *, include_embedding=True):
    records = records_for_node(node)
    for record in records:
        actual = vector.get_record(
            record.id, account_id=record.filters["account_id"], include_embedding=include_embedding,
        )
        if (actual is None or actual.uri != record.uri or actual.level != record.level or actual.text != record.text
                or ('canonical_revision' in record.metadata and
                    str(actual.metadata.get('canonical_revision')) != str(record.metadata['canonical_revision']))
                or any(actual.filters.get(key) != value for key, value in record.filters.items())):
            raise VectorProjectionMismatch('index record is not queryable or differs from canonical data; '
                                           'wait for indexing or repair the target index before importing')
    return len(records)
