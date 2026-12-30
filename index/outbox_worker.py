# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""OutboxWorker: Async index synchronization from OutboxEvents.

Processes OutboxEvents to update the vector index:
1. Read OutboxEvent from store
2. Handle event by type:
   - UPSERT_CONTEXT: Embed and upsert leaf node records
   - UPSERT_DIRECTORY: Generate directory summary and upsert
   - DELETE_CONTEXT: Remove from vector index
3. Delete event on success

Happy path: event → process → delete
Failure path: retry with exponential backoff → DLQ after MAX_RETRY
"""

import hashlib
import inspect
import json
import logging
import re
import uuid
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Protocol, cast

from billing.context import BillingContext, billing_scope
from billing.models import MeterKey, QuotaDecision, QuotaExceededError
from core.dreaming_evidence import matches_node_version
from core.errors import NodeNotFoundError, WriteRejectedBeforePersistenceError
from core.interfaces import LLM, ContextFS, Embedder, VectorIndex
from core.models import ContextNode, IndexRecord, OutboxEvent, RequestContext
from core.projection_ownership import projection_owner
from fs.sql_adapter.tenant_fence import AccountFenceBusyError, InactiveAccountError
from index.index_record_builder import _extract_account_id
from index.vector_projection import VectorProjection
from providers.token_tracker import (
    distributed_usage_scope,
    embedding_scope_weights,
    pop_bucket,
    push_bucket,
    request_usage_scope,
    usage_scope,
)
from retrieval.bm25_index import Bm25Index, build_code_bm25_document

logger = logging.getLogger(__name__)

_MEMORY_OWNER_PATTERN = re.compile(
    r"^ctx://(?P<account>[^/]+)/(?P<owner_type>users|agents)/(?P<owner_id>[^/]+)/"
)
_RESOURCE_PATTERN = re.compile(r"^ctx://(?P<account>[^/]+)/resources(?:/|$)")

DEFAULT_MAX_RETRY: int = 5
DEFAULT_BASE_DELAY_MS: int = 1000
DEFAULT_MAX_DELAY_MS: int = 60000


@contextmanager
def _worker_usage_scope(ctx: RequestContext | None, stage: str):
    scope = request_usage_scope(ctx) if ctx is not None else usage_scope("", "")
    billing_ctx = ctx if ctx is not None else BillingContext(account_id="")
    with scope, billing_scope(billing_ctx, transport="worker", stage=stage):
        yield


class _AgentMemoryQuotaDeferredError(WriteRejectedBeforePersistenceError):
    pass


class _DurableDeletePayloadFS(Protocol):
    def is_tombstoned(self, uri: str, ctx: RequestContext) -> bool: ...

    def delete_node_payload(self, uri: str, ctx: RequestContext) -> None: ...


@dataclass
class WorkerResult:
    """Result of processing a single OutboxEvent."""

    event_id: str
    success: bool
    records_upserted: int = 0
    error_message: str = ""
    moved_to_dlq: bool = False
    deferred: bool = False


@dataclass
class WorkerConfig:
    """Configuration for OutboxWorker."""

    max_retry: int = DEFAULT_MAX_RETRY
    base_delay_ms: int = DEFAULT_BASE_DELAY_MS
    max_delay_ms: int = DEFAULT_MAX_DELAY_MS
    processing_batch_size: int = 16


class OutboxWorker:
    """Processes OutboxEvents to synchronize the vector index.

    Event types:
    - UPSERT_CONTEXT: Embed and upsert leaf node records
    - UPSERT_DIRECTORY: Generate directory summary and upsert
    - DELETE_CONTEXT: Remove from vector index
    - ARCHIVE_CONTEXT: Remove from vector index (soft-deleted node)

    Events that fail are retried with exponential backoff.
    Events exceeding MAX_RETRY are moved to the dead letter queue (DLQ).
    """

    def __init__(
        self,
        vector_index: VectorIndex | None,
        embedder: Embedder | None,
        config: WorkerConfig | None = None,
        fs: ContextFS | None = None,
        llm: LLM | None = None,
        directory_summary_enabled: bool = True,
        bm25_index: Bm25Index | None = None,
        agent_memory_handler=None,
        memory_projection_handler=None,
        edge_projection_components=None,
        dreaming=None,
        evaluate_billing_quota: Callable[[str, str], QuotaDecision | None] | None = None,
        *,
        feedback_handler=None,
    ) -> None:
        """Initialize the OutboxWorker.

        Args:
            vector_index: Vector index for upsert when enabled
            embedder: Embedder for generating embeddings when enabled
            config: Worker configuration (optional)
            fs: ContextFS for reading directory children (required for UPSERT_DIRECTORY)
            llm: LLM for generating directory summaries (required for UPSERT_DIRECTORY)
            directory_summary_enabled: If False, skip UPSERT_DIRECTORY events
            bm25_index: Optional shared lexical index for code IndexRecords
        """
        self._vector_index = vector_index
        self._embedder = embedder
        self._projection = (
            VectorProjection(vector_index, embedder)
            if vector_index is not None
            else None
        )
        self._config = config or WorkerConfig()
        self._fs = fs
        self._llm = llm
        self._directory_summary_enabled = directory_summary_enabled
        self._evaluate_billing_quota = evaluate_billing_quota
        self._bm25_index = bm25_index if embedder is not None else None
        self._agent_memory_handler = agent_memory_handler
        self._feedback_handler = feedback_handler
        self._utility_rebuild_handler: Callable[[OutboxEvent], None] | None = None
        self._dreaming = dreaming
        self._memory_projection_handler = (
            memory_projection_handler if embedder is not None else None
        )
        self._edge_projection_store, self._edge_projection_profile = (
            (edge_projection_components or (None, None)) if embedder is not None else (None, None)
        )
        self._graph_poll_accounts = ContextVar("graph_projection_poll_accounts", default=None)

    def _project_graph_account(self, account):
        """Bound work to one due drain per account in this polling context.

        Durable PROJECT_GRAPH events retain retry/restart discovery; there is
        no lifetime cache of tenants. Standalone process_event calls also work.
        """
        polled = self._graph_poll_accounts.get()
        if polled is not None:
            if account in polled:
                return 0
            polled.add(account)
        store = self._edge_projection_store
        if self._has_real_method(store, "has_due_work") and not store.has_due_work(
                account, profile=self._edge_projection_profile):
            return 0
        return store.drain_sync(account, self._embedder, self._edge_projection_profile)

    def _drain_graph(self, accounts, stats):
        if self._edge_projection_store is None:
            return
        for account in sorted(set(accounts)):
            try:
                count = self._project_graph_account(account)
                stats["edge_projections"] = stats.get("edge_projections",0) + count
            except Exception:
                stats["edge_projection_failures"] = stats.get("edge_projection_failures",0) + 1
                logger.exception("Graph projection drain failed for account %s",account)

    def _upsert_code_bm25(self, records: list[IndexRecord]) -> None:
        if self._bm25_index is None:
            return
        documents = [
            document
            for record in records
            if (document := build_code_bm25_document(record)) is not None
        ]
        if documents:
            self._bm25_index.bulk_upsert(documents)

    def _delete_bm25(self, record_ids: list[str]) -> None:
        if self._bm25_index is not None:
            self._bm25_index.delete(record_ids)

    def _rejects_memory_write(self, account_id: str) -> bool:
        if self._evaluate_billing_quota is None or not account_id:
            return False
        decision = self._evaluate_billing_quota(account_id, MeterKey.OP_MEMORY_WRITE)
        return decision is not None and decision.mode == "enforce" and decision.action == "reject"

    def process_event(
        self,
        event: OutboxEvent,
        ctx: RequestContext | None = None,
    ) -> WorkerResult:
        """Process a single OutboxEvent.

        Routes to appropriate handler based on event_type.

        Args:
            event: OutboxEvent to process
            ctx: RequestContext (required for UPSERT_DIRECTORY)

        Returns:
            WorkerResult with success status
        """
        if (
            event.retry_count >= self._config.max_retry
            and not self._is_durable_delete_event(event)
        ):
            return self._handle_max_retry_exceeded(event)

        try:
            event_type = event.event_type

            if event_type == "DREAM_MEMORY":
                from commit.dreaming_promotion import PromotionArchiveBlockedError

                resolved_ctx = ctx or self._build_request_context(event)
                if self._dreaming is None or resolved_ctx is None:
                    raise ValueError("Dreaming event requires an enabled memory owner")

                def allow_semantic() -> bool:
                    return not self._rejects_memory_write(resolved_ctx.account_id)

                try:
                    with _worker_usage_scope(self._usage_context_for_event(event, resolved_ctx), "dream_memory"):
                        if self._evaluate_billing_quota is None or not resolved_ctx.account_id:
                            self._dreaming.process(event, resolved_ctx)
                        else:
                            self._dreaming.process(event, resolved_ctx, allow_semantic=allow_semantic)
                except PromotionArchiveBlockedError as error:
                    return WorkerResult(event_id=event.event_id, success=False, error_message=str(error),
                                        deferred=not error.terminal, moved_to_dlq=error.terminal)
                return WorkerResult(event_id=event.event_id, success=True, records_upserted=0)
            elif event_type == "ASSESS_TRACE":
                if self._feedback_handler is None:
                    raise RuntimeError("feedback handler is unavailable")
                self._feedback_handler(event)
                return WorkerResult(event_id=event.event_id, success=True, records_upserted=0)
            elif event_type == "REBUILD_UTILITY":
                from core.feedback import FeedbackAuthorizationPending

                if self._utility_rebuild_handler is None:
                    raise RuntimeError("utility rebuild handler is unavailable")
                try:
                    self._utility_rebuild_handler(event)
                except FeedbackAuthorizationPending as error:
                    return WorkerResult(event_id=event.event_id, success=False, error_message=str(error), deferred=True)
                return WorkerResult(event_id=event.event_id, success=True)
            elif event_type == "EXTRACT_AGENT_MEMORY":
                if self._agent_memory_handler is None:
                    raise RuntimeError("agent memory handler is unavailable")
                agent_ctx = RequestContext(**event.payload["context"])
                def require_model_quota() -> None:
                    if self._rejects_memory_write(agent_ctx.account_id):
                        raise _AgentMemoryQuotaDeferredError("Agent memory awaits account write quota")

                try:
                    with _worker_usage_scope(agent_ctx, "agent_memory"):
                        if self._evaluate_billing_quota is None:
                            self._agent_memory_handler(event)
                        else:
                            self._agent_memory_handler(event, require_model_quota=require_model_quota)
                except (_AgentMemoryQuotaDeferredError, QuotaExceededError) as error:
                    return WorkerResult(event_id=event.event_id, success=False, error_message=str(error), deferred=True)
                return WorkerResult(event_id=event.event_id, success=True, records_upserted=0)
            elif event_type == "UPSERT_CONTEXT":
                resolved_ctx = ctx or self._build_request_context(event)
                usage_ctx = (
                    self._usage_context_for_event(event, resolved_ctx)
                    if resolved_ctx
                    else None
                )
                with _worker_usage_scope(usage_ctx, "outbox_embed"), ExitStack() as stack:
                    if (event.payload.get("agent_memory_version") == 1
                            and self._has_real_method(self._fs, "resource_mutation_lock")):
                        stack.enter_context(self._fs.resource_mutation_lock(event.uri, resolved_ctx))
                    return self._process_upsert_context(event, resolved_ctx)
            elif event_type == "UPSERT_DIRECTORY":
                resolved_ctx = ctx or self._build_request_context(event)
                usage_ctx = (
                    self._usage_context_for_event(event, resolved_ctx)
                    if resolved_ctx
                    else None
                )
                with _worker_usage_scope(usage_ctx, "directory_summary"):
                    return self._process_upsert_directory(event, resolved_ctx)
            elif event_type == "DELETE_CONTEXT":
                return self._process_delete_context(event, ctx)
            elif event_type == "ARCHIVE_CONTEXT" and event.payload.get("evidence_directory_cleanup"):
                from service.evidence_directory import directory_lock
                if self._fs is None:
                    raise RuntimeError("evidence directory cleanup requires canonical storage")
                resolved_ctx = ctx or self._build_request_context(event)
                with directory_lock(self._fs, event.uri, resolved_ctx):
                    try:
                        node = self._fs.read_node(event.uri, resolved_ctx)
                    except NodeNotFoundError:
                        node = None
                    if node is not None and not node.metadata.get("evidence_directory_invalidated"):
                        return WorkerResult(event_id=event.event_id, success=True, records_upserted=0)
                    return self._process_archive_context(event)
            elif event_type == "ARCHIVE_CONTEXT":
                return self._process_archive_context(event, ctx)
            elif event_type == "PROJECT_GRAPH":
                if self._edge_projection_store is None:
                    raise ValueError("Graph projection worker is not enabled")
                resolved_ctx = ctx or self._build_request_context(event)
                if resolved_ctx is None:
                    raise ValueError("Missing graph projection account")
                count = self._project_graph_account(resolved_ctx.account_id)
                if self._edge_projection_store.unfinished(resolved_ctx.account_id,event.payload["edge_id"]):
                    return WorkerResult(
                        event_id=event.event_id, success=False,
                        records_upserted=count, deferred=True,
                    )
                return WorkerResult(event_id=event.event_id,success=True,records_upserted=count)
            else:
                logger.warning("Unknown event type: %s", event_type)
                return WorkerResult(
                    event_id=event.event_id,
                    success=True,
                    records_upserted=0,
                )

        except Exception as e:
            logger.error(
                "Failed to process event %s: %s",
                event.event_id, e, exc_info=True,
            )
            return WorkerResult(
                event_id=event.event_id,
                success=False,
                records_upserted=0,
                error_message=str(e),
            )

    def _process_upsert_context(
        self, event: OutboxEvent, ctx: RequestContext | None = None,
    ) -> WorkerResult:
        """Process UPSERT_CONTEXT event for leaf node.

        Flow:
        1. Extract IndexRecords from payload
        2. Embed record texts
        3. Upsert to vector index

        Args:
            event: OutboxEvent with leaf node records

        Returns:
            WorkerResult with success status
        """
        revision = event.payload.get("canonical_write_revision")
        if revision is not None:
            if self._fs is None or ctx is None:
                raise ValueError("Versioned write projection requires canonical node storage")
            try:
                current = self._fs.read_node(event.uri, ctx)
            except NodeNotFoundError:
                return WorkerResult(event_id=event.event_id, success=True)
            if not matches_node_version(current.metadata, revision["version"], revision["created_at"]):
                return WorkerResult(event_id=event.event_id, success=True)

        if self._projection is None:
            self._confirm_node_publication(event, ctx)
            return WorkerResult(event_id=event.event_id, success=True)

        records = self._extract_records(event)
        if event.payload.get("agent_memory_version") == 1:
            if self._fs is None:
                raise RuntimeError("agent memory indexing requires current node storage")
            from index.index_record_builder import build_index_records
            try:
                node = self._fs.read_node(event.uri, self._build_request_context(event))
                records = build_index_records(node)
            except NodeNotFoundError:
                records = []
            current_ids = {record.id for record in records}
            obsolete = [key for key in event.payload.get("ids_to_delete", []) if key not in current_ids]
            if obsolete:
                self._projection.delete(obsolete, account_id=_extract_account_id(event.uri))
                self._delete_bm25(obsolete)
        records = self._current_projection_records(event, records)
        if not records:
            logger.warning("Event %s has no records to index", event.event_id)
            return WorkerResult(
                event_id=event.event_id,
                success=True,
                records_upserted=0,
            )

        projected_records = records
        if self._projection.has_embeddings:
            inputs = self._embedding_scope_inputs(event, records)
            with distributed_usage_scope(embedding_scope_weights(inputs), inputs=inputs):
                embeddings = self._projection.embed(records)
            projected_records = self._augment_with_embeddings(records, embeddings)
        if not self._publish_context_records(event, records, projected_records):
            return WorkerResult(event_id=event.event_id, success=True, records_upserted=0)

        logger.info(
            "Successfully processed UPSERT_CONTEXT %s, "
            "upserted %d records for URI %s",
            event.event_id, len(records), event.uri,
        )

        return WorkerResult(
            event_id=event.event_id,
            success=True,
            records_upserted=len(records),
        )

    def _publish_context_records(self, event, records, projected_records, *, confirm_ownership=None):
        from index.evidence_projection import memory_projection_guard

        with memory_projection_guard(self._fs, event, records) as can_publish:
            if not can_publish:
                return False
            self._projection.upsert(projected_records)
            if confirm_ownership is not None:
                confirm_ownership()
            self._upsert_code_bm25(records)
            return True

    def _confirm_node_publication(self, event: OutboxEvent, ctx: RequestContext | None) -> None:
        if self._fs is None or ctx is None:
            raise ValueError("Outbox publication confirmation requires storage and request context")
        try:
            if self._has_real_method(self._fs, "read_node_fields"):
                self._fs.read_node_fields(event.uri, ctx, "abstract")
            else:
                self._fs.read_node(event.uri, ctx)
        except NodeNotFoundError:
            if self._has_real_method(self._fs, "is_tombstoned") and self._fs.is_tombstoned(event.uri, ctx):
                return
            if (
                self._has_real_method(self._fs, "archived_node_version")
                and self._fs.archived_node_version(event.uri, ctx) is not None
            ):
                return
            raise

    @staticmethod
    def _projection_record_fingerprint(records: list[IndexRecord]) -> str:
        values = [(item.id, item.uri, item.level, item.text, item.filters, item.metadata)
                  for item in records]
        return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()

    def _is_memory_projection_event(self, event: OutboxEvent) -> bool:
        return bool(self._memory_projection_handler is not None
                    and event.payload.get("dreaming_visibility") is not True
                    and _MEMORY_OWNER_PATTERN.match(event.uri)
                    and "/memories/" in event.uri
                    and event.event_type in {"UPSERT_CONTEXT", "ARCHIVE_CONTEXT", "DELETE_CONTEXT"})

    def _sync_creation_time(self, event, records, node=None):
        if event.event_type != "UPSERT_CONTEXT":
            return records
        if node is None and not any(
            r.filters.get("context_type") == "SKILL" or r.metadata.get("context_type") == "SKILL"
            or r.metadata.get("node_type") == "directory"
            for r in records
        ):
            return records
        if node is None and self._fs is not None:
            try:
                node = self._fs.read_node(event.uri, self._build_request_context(event))
            except NodeNotFoundError:
                return records
        if isinstance(node, ContextNode) and (
            node.context_type == "SKILL" or node.metadata.get("node_type") == "directory"
        ):
            from index.index_record_builder import creation_metadata

            if creation := creation_metadata(node):
                for record in records:
                    record.metadata.update(creation)
                event.payload["records"] = [asdict(r) for r in records]
        return records

    def _current_projection_records(self, event: OutboxEvent, records: list[IndexRecord]) -> list[IndexRecord]:
        lexical_only = self._projection is not None and not self._projection.has_embeddings
        visibility_event = event.payload.get("dreaming_visibility") is True
        if not (visibility_event or lexical_only or self._is_memory_projection_event(event) or (
                self._fs is not None and _MEMORY_OWNER_PATTERN.match(event.uri)
                and "/memories/" in event.uri
                and event.event_type in {"UPSERT_CONTEXT", "ARCHIVE_CONTEXT"})):
            return self._sync_creation_time(event, records)
        if self._fs is None:
            raise RuntimeError("memory projection requires canonical node storage")
        from index.index_record_builder import build_agfs_lexical_records, build_index_records

        ctx = self._build_request_context(event)
        try:
            node = self._fs.read_node(event.uri, ctx)
        except NodeNotFoundError:
            if lexical_only and not visibility_event:
                self._confirm_node_publication(event, ctx)
            return []
        if node.metadata.get("evidence_directory_invalidated"):
            return []
        if self._hides_dreaming_projection(node.metadata) or (
            visibility_event and not matches_node_version(
                node.metadata, event.payload.get("expected_version"), event.payload.get("expected_created_at"),
            )
        ):
            return []
        if lexical_only:
            current = build_agfs_lexical_records(node)
        elif (node.context_type != "MEMORY" or node.metadata.get("node_type") == "directory"
                and not node.metadata.get("evidence_source_refs")):
            return self._sync_creation_time(event, records, node)
        else:
            current = build_index_records(node)
        event.payload["records"] = [asdict(record) for record in current]
        event.payload["_memory_projection_version"] = node.metadata.get("version")
        event.payload["_memory_projection_fingerprint"] = self._projection_record_fingerprint(current)
        return current

    def _hides_dreaming_projection(self, metadata: dict) -> bool:
        if self._dreaming is None:
            return False
        from commit.dreaming import projection_hidden

        return projection_hidden(metadata, datetime.now(UTC))

    def _notify_memory_projection(self, event: OutboxEvent, result: WorkerResult) -> None:
        if not self._is_memory_projection_event(event):
            return
        event = self._archive_projection_event(event)
        if event.event_type == "UPSERT_CONTEXT" and result.records_upserted == 0:
            return
        if self._fs is None:
            raise RuntimeError("memory projection requires canonical node storage")
        ctx = self._build_request_context(event)
        try:
            node = self._fs.read_node(event.uri, ctx)
        except NodeNotFoundError:
            node = None
        if event.event_type == "UPSERT_CONTEXT":
            if node is None or node.context_type != "MEMORY" or node.metadata.get("node_type") == "directory":
                return
            from index.index_record_builder import build_index_records

            fingerprint = self._projection_record_fingerprint(build_index_records(node))
            if (fingerprint != event.payload.get("_memory_projection_fingerprint")
                    or node.metadata.get("version") != event.payload.get("_memory_projection_version")):
                raise RuntimeError("canonical memory changed during indexing")
        elif node is not None:
            return
        self._memory_projection_handler(event, ctx)

    def _process_upsert_directory(
        self,
        event: OutboxEvent,
        ctx: RequestContext | None,
    ) -> WorkerResult:
        """Process UPSERT_DIRECTORY event for parent directory.

        Flow:
        1. Check fs and llm are available
        2. Use DirectoryEventHandler for DAG-style bottom-up processing
        3. Handler waits for subdirectory summaries before generating parent
        4. Handler uses fallback when LLM fails
        5. Handler vectorizes and stores to database

        Args:
            event: OutboxEvent with directory URI
            ctx: RequestContext (required for FS access)

        Returns:
            WorkerResult with success status
        """
        if not self._directory_summary_enabled:
            logger.info("UPSERT_DIRECTORY skipped (directory summary disabled): %s", event.uri)
            return WorkerResult(
                event_id=event.event_id,
                success=True,
                records_upserted=0,
            )

        if not self._fs or not self._llm:
            raise ValueError(
                "UPSERT_DIRECTORY requires fs and llm. "
                "Initialize OutboxWorker with fs and llm parameters."
            )

        if not ctx:
            raise ValueError(
                "UPSERT_DIRECTORY requires RequestContext. "
                "Pass ctx parameter to process_event()."
            )

        if self._evaluate_billing_quota is not None and ctx.account_id:
            decision = self._evaluate_billing_quota(ctx.account_id, MeterKey.OP_MEMORY_WRITE)
            if decision is not None and decision.mode == "enforce" and (
                decision.action == "reject" or decision.degraded_flags.get("directory_summary") is False
            ):
                return WorkerResult(event_id=event.event_id, success=True)

        from index.directory_event_handler import DirectoryEventHandler

        handler = DirectoryEventHandler(
            fs=self._fs,
            llm=self._llm,
            embedder=self._embedder,
            vector_index=self._vector_index,
        )

        result = handler.process_directory_event(event, ctx)

        if not result.success:
            logger.error(
                "Failed to process directory event %s: %s",
                event.uri, result.error_message
            )
            return WorkerResult(
                event_id=event.event_id,
                success=False,
                records_upserted=0,
                error_message=result.error_message,
            )

        logger.info(
            "Successfully processed UPSERT_DIRECTORY %s, "
            "completed %d directories, failed %d directories",
            event.event_id,
            result.stats.completed_dirs,
            result.stats.failed_dirs,
        )

        # Store actual record IDs and written directory URIs in payload
        # so that the post-upsert tombstone rollback can clean them up
        # without querying the (potentially already moved) filesystem.
        if result.record_ids:
            event.payload["records"] = [
                {"id": rid} for rid in result.record_ids
            ]
        if result.written_dir_uris:
            event.payload["written_dir_uris"] = result.written_dir_uris

        return WorkerResult(
            event_id=event.event_id,
            success=True,
            records_upserted=result.stats.completed_dirs,
        )

    @staticmethod
    def _has_real_method(instance, name: str) -> bool:
        """Return whether ``name`` is defined by the instance's real class."""

        return instance is not None and callable(getattr(type(instance), name, None))

    def _cleanup_tombstoned_payload(
        self,
        event: OutboxEvent,
        ctx: RequestContext | None,
    ) -> None:
        """Finish an AGFS durable delete before the event can be acknowledged."""

        if ctx is None or self._fs is None or not all(
            self._has_real_method(self._fs, method)
            for method in ("is_tombstoned", "delete_node_payload")
        ):
            return
        fs = cast(_DurableDeletePayloadFS, self._fs)
        if fs.is_tombstoned(event.uri, ctx):
            fs.delete_node_payload(event.uri, ctx)

    def _process_delete_context(
        self,
        event: OutboxEvent,
        ctx: RequestContext | None,
    ) -> WorkerResult:
        """Process DELETE_CONTEXT event.

        If the payload contains ``ids_to_delete`` (emitted by move_node),
        use those directly — they correctly include the L2 /content.md
        suffix.  Otherwise, fall back to deriving ids from the event URI.

        Args:
            event: OutboxEvent with deleted URI
            ctx: RequestContext for tombstoned AGFS payload cleanup

        Returns:
            WorkerResult with success status
        """
        deleted = self._delete_index_records(event)
        self._cleanup_tombstoned_payload(event, ctx)

        logger.info(
            "Successfully processed DELETE_CONTEXT %s, "
            "deleted %d records for URI %s",
            event.event_id, deleted, event.uri,
        )

        return WorkerResult(
            event_id=event.event_id,
            success=True,
            records_upserted=0,
        )

    @staticmethod
    def _archive_projection_event(event: OutboxEvent) -> OutboxEvent:
        if event.event_type == "ARCHIVE_CONTEXT" and "canonical_archive_source" in event.payload:
            from fs.agfs_adapter.archive_receipts import archive_source_uri

            return replace(event, uri=archive_source_uri(event))
        if event.event_type == "ARCHIVE_CONTEXT" and "dreaming_archive_source" in event.payload:
            from fs.agfs_adapter.dreaming import archive_source_uri

            return replace(event, uri=archive_source_uri(event))
        return event

    def _process_archive_context(self, event: OutboxEvent, ctx: RequestContext | None = None) -> WorkerResult:
        """Process ARCHIVE_CONTEXT event.

        Removes vector index records for the archived node so it no
        longer appears in search results.  Uses pre-built ids_to_delete
        from the payload (same approach as DELETE_CONTEXT).

        Args:
            event: OutboxEvent with archived URI

        Returns:
            WorkerResult with success status
        """
        event = self._archive_projection_event(event)
        if event.payload.get("canonical_archive_source"):
            from fs.agfs_adapter.archive_receipts import read_receipt, retain_receipt

            ctx = ctx or self._build_request_context(event)
            revision = event.payload["canonical_archive_revision"]
            receipt = read_receipt(self._fs, event.uri, ctx, event.payload["operation_id"],
                                   created_at=revision["created_at"])
            if receipt is None:
                retain_receipt(self._fs, event.uri, ctx)
                receipt = read_receipt(self._fs, event.uri, ctx, event.payload["operation_id"],
                                       created_at=revision["created_at"])
            if receipt is None or receipt["version"] != revision["version"]:
                return WorkerResult(event_id=event.event_id, success=True)
            try:
                node = self._fs.read_node(event.uri, ctx)
            except NodeNotFoundError:
                node = None
            if node is not None:
                # Rebuild a replacement's projection instead of applying the old archive to it.
                from commit.code_resource_events import build_code_resource_write_event

                current = build_code_resource_write_event(node)
                current.event_id = event.event_id
                retired = set(event.payload["ids_to_delete"]) - {
                    record["id"] for record in current.payload["records"]
                }
                if retired and self._projection is not None:
                    self._projection.delete(sorted(retired), account_id=_extract_account_id(event.uri))
                    self._delete_bm25(sorted(retired))
                return self._process_upsert_context(current, ctx)
            self._delete_index_records(event)
            return WorkerResult(event_id=event.event_id, success=True, records_upserted=0)
        if event.payload.get("dreaming_visibility") is True:
            ctx = ctx or self._build_request_context(event)
            if self._fs is None or ctx is None:
                raise ValueError("Dreaming visibility projection requires canonical node storage")
            try:
                node = self._fs.read_node(event.uri, ctx)
            except NodeNotFoundError:
                return WorkerResult(event_id=event.event_id, success=True)
            if (not matches_node_version(node.metadata, event.payload.get("expected_version"),
                                         event.payload.get("expected_created_at"))
                    or not self._hides_dreaming_projection(node.metadata)):
                return WorkerResult(event_id=event.event_id, success=True)
        archive_revision = event.payload.get("canonical_archive_revision") or event.payload.get(
            "dreaming_archive_revision"
        )
        if archive_revision is not None:
            ctx = ctx or self._build_request_context(event)
            if self._fs is None or ctx is None:
                raise ValueError("Versioned archive projection requires canonical node storage")
            created_at = archive_revision["created_at"]
            if not created_at or self._fs.archived_node_version(
                event.uri, ctx, created_at=created_at,
            ) != archive_revision["version"]:
                return WorkerResult(event_id=event.event_id, success=True)
        deleted = self._delete_index_records(event)
        logger.info(
            "Successfully processed ARCHIVE_CONTEXT %s, "
            "deleted %d records for URI %s",
            event.event_id, deleted, event.uri,
        )
        return WorkerResult(event_id=event.event_id, success=True)

    def _delete_index_records(self, event: OutboxEvent) -> int:
        if self._projection is None:
            return 0
        ids_to_delete = event.payload.get("ids_to_delete")
        if not ids_to_delete:
            from index.index_record_builder import build_record_id
            l2_uri = event.uri.rstrip("/") + "/content.md"
            ids_to_delete = [
                build_record_id(event.uri, 0),
                build_record_id(event.uri, 1),
                build_record_id(l2_uri, 2),
            ]

        ids_to_delete = list(ids_to_delete)
        activation_id = IndexRecord.generate_id(event.uri,3)
        if activation_id not in ids_to_delete:
            ids_to_delete.append(activation_id)
        self._projection.delete(ids_to_delete, account_id=_extract_account_id(event.uri))
        self._delete_bm25(ids_to_delete)
        return len(ids_to_delete)

    def calculate_backoff(self, retry_count: int) -> timedelta:
        """Calculate exponential backoff delay.

        Args:
            retry_count: Current retry count

        Returns:
            Timedelta for delay before next retry
        """
        exponent = min(max(retry_count, 0), 30)
        delay_ms = self._config.base_delay_ms * (2 ** exponent)
        delay_ms = min(delay_ms, self._config.max_delay_ms)
        return timedelta(milliseconds=delay_ms)

    def should_retry(self, event: OutboxEvent, result: WorkerResult) -> bool:
        """Check if event should be retried.

        Args:
            event: The OutboxEvent that was processed
            result: Result from process_event

        Returns:
            True if event should be retried
        """
        if result.success:
            return False
        if self._is_durable_delete_event(event):
            return True
        if event.retry_count >= self._config.max_retry:
            return False
        return True

    @staticmethod
    def _is_durable_delete_event(event: OutboxEvent) -> bool:
        """Return whether DELETE must remain live until payload cleanup succeeds."""

        return bool(
            event.event_type == "DELETE_CONTEXT"
            and event.payload.get("durable_delete") is True
        )

    def _extract_records(self, event: OutboxEvent) -> list[IndexRecord]:
        """Extract IndexRecords from event payload.

        Args:
            event: OutboxEvent with payload

        Returns:
            List of IndexRecords to upsert

        Raises:
            ValueError: If payload format is invalid
        """
        payload = event.payload

        # Payload should contain "records" array
        if "records" not in payload:
            raise ValueError(f"Event payload missing 'records': {event.event_id}")

        records_data = payload["records"]
        if not isinstance(records_data, list):
            raise ValueError(f"Event 'records' is not a list: {event.event_id}")

        # Reconstruct IndexRecord objects
        records: list[IndexRecord] = []
        for record_dict in records_data:
            # Validate required fields
            required_fields = {"id", "uri", "level", "text", "filters"}
            missing = required_fields - record_dict.keys()
            if missing:
                raise ValueError(
                    f"Record missing fields {missing}: {event.event_id}"
                )

            # Validate mandatory filters (cross-tenant leakage prevention)
            if "account_id" not in record_dict["filters"]:
                raise ValueError(
                    f"Record missing account_id in filters: {event.event_id}. "
                    "This causes SILENT cross-tenant leakage!"
                )
            if "owner_space" not in record_dict["filters"]:
                raise ValueError(
                    f"Record missing owner_space in filters: {event.event_id}. "
                    "This causes SILENT cross-tenant leakage!"
                )

            record = IndexRecord(
                id=record_dict["id"],
                uri=record_dict["uri"],
                level=record_dict["level"],
                text=record_dict["text"],
                filters=record_dict["filters"],
                metadata=record_dict.get("metadata", {}),
            )
            records.append(record)

        # SECURITY: Validate all record account_ids match event URI
        # This prevents cross-tenant injection via malicious payloads
        try:
            expected_account = event.uri.split("://")[1].split("/")[0]
        except (IndexError, AttributeError):
            raise ValueError(
                f"Cannot extract account from event URI: {event.uri}"
            )

        for record in records:
            record_account = record.filters.get("account_id", "")
            if record_account != expected_account:
                raise ValueError(
                    f"Record account_id '{record_account}' does not match "
                    f"event URI account '{expected_account}': {event.event_id}. "
                    "Possible cross-tenant injection attempt!"
                )

        return records

    def _augment_with_embeddings(
        self,
        records: list[IndexRecord],
        embeddings: list[list[float]],
    ) -> list[IndexRecord]:
        """Augment IndexRecords with embedding vectors.

        Some VectorIndex implementations need embeddings in the record.
        This adds embeddings to metadata for those implementations.

        Args:
            records: IndexRecords without embeddings
            embeddings: Embedding vectors

        Returns:
            Augmented records with embeddings in metadata
        """
        from index.embedding_metadata import augment_with_embeddings

        return augment_with_embeddings(records, embeddings, self._embedder)

    def _handle_max_retry_exceeded(self, event: OutboxEvent) -> WorkerResult:
        """Handle event that has exceeded max retry attempts.

        Args:
            event: OutboxEvent with retry_count >= MAX_RETRY

        Returns:
            WorkerResult indicating DLQ transfer
        """
        logger.error(
            "Event %s exceeded max retry (%d), moving to DLQ",
            event.event_id, self._config.max_retry,
        )
        return WorkerResult(
            event_id=event.event_id,
            success=False,
            records_upserted=0,
            error_message="Max retry exceeded",
            moved_to_dlq=True,
        )

    def _handle_processing_result(
        self,
        event: OutboxEvent,
        node_uri: str,
        outbox_store,
        result: WorkerResult,
        stats: dict,
    ) -> None:
        """Handle the result of processing an event.

        Args:
            event: The OutboxEvent that was processed
            node_uri: URI of the associated node
            outbox_store: OutboxStore instance
            result: Processing result
            stats: Statistics dict to update
        """
        try:
            self._ensure_processing_owned(outbox_store, event, node_uri)
        except Exception:
            logger.warning("Event %s awaits its processing lease owner", event.event_id, exc_info=True)
            stats["skipped"] += 1
            return
        if result.success:
            self._notify_memory_projection(event, result)
            if (self._dreaming is not None and event.event_type == "UPSERT_CONTEXT"
                    and event.payload.get("dreaming_visibility") is not True):
                ctx = self._build_request_context(event)
                if ctx is not None:
                    self._dreaming.projection_ready(event.uri, ctx, outbox_store)
            outbox_store.mark_done(event, node_uri)
            stats["succeeded"] += 1
            return

        if result.deferred:
            next_retry_at = datetime.now(UTC) + self.calculate_backoff(0)
            outbox_store.defer(event, node_uri, next_retry_at)
            stats["deferred"] = stats.get("deferred", 0) + 1
            return

        reason = str(result.error_message or "").strip()
        previous_reason = str(event.payload.get("failure_reason") or "").strip()
        if reason and (reason != "Max retry exceeded" or not previous_reason):
            event.payload["failure_reason"] = reason

        if result.moved_to_dlq or not self.should_retry(event, result):
            # Move to DLQ if explicitly marked or retries exhausted
            outbox_store.move_to_dlq(event, node_uri)
            stats["moved_to_dlq"] += 1
            if not result.moved_to_dlq:
                logger.error(
                    "Event %s exceeded max retry, moved to DLQ",
                    event.event_id
                )
        else:
            # Schedule for retry
            backoff = self.calculate_backoff(event.retry_count)
            next_retry_at = datetime.now(UTC) + backoff
            retry_number = event.retry_count + 1
            outbox_store.increment_retry(event, node_uri, next_retry_at)
            outbox_store.release(event, node_uri)
            stats["failed"] += 1
            logger.info(
                "Event %s scheduled for retry #%d in %s",
                event.event_id, retry_number, backoff
            )

    def _build_request_context(self, event: OutboxEvent) -> RequestContext | None:
        """Build a minimal RequestContext for event processing when possible."""
        match = _MEMORY_OWNER_PATTERN.match(event.uri)
        if not match:
            resource_match = _RESOURCE_PATTERN.match(event.uri)
            if not resource_match:
                return None
            return RequestContext(
                account_id=resource_match.group("account"),
                user_id="outbox-worker",
                agent_id="outbox-worker",
                session_id=f"outbox:{event.event_id}",
                trace_id=f"outbox:{event.event_id}",
            )

        account_id = match.group("account")
        owner_type = match.group("owner_type")
        owner_id = match.group("owner_id")
        user_id = owner_id if owner_type == "users" else "outbox-worker"
        if owner_type == "agents" and event.event_type == "DREAM_MEMORY":
            user_id = ""

        return RequestContext(
            account_id=account_id,
            user_id=user_id,
            agent_id=owner_id if owner_type == "agents" else "outbox-worker",
            session_id=f"outbox:{event.event_id}",
            trace_id=f"outbox:{event.event_id}",
        )

    @staticmethod
    def _usage_context_for_event(
        event: OutboxEvent,
        ctx: RequestContext,
    ) -> RequestContext:
        """Map provider usage to the memory owner without changing worker identity."""
        match = _MEMORY_OWNER_PATTERN.match(event.uri)
        if not match:
            return ctx
        owner_id = match.group("owner_id")
        if match.group("owner_type") == "users":
            return replace(ctx, user_id=owner_id, agent_id="")
        return replace(ctx, user_id="outbox-worker", agent_id=owner_id)

    def _embedding_scope_inputs(self, event, records):
        ctx = self._build_request_context(event)
        ctx = self._usage_context_for_event(event, ctx) if ctx else None
        inputs = []
        for record in records:
            account = record.filters.get('account_id') or (ctx.account_id if ctx else '')
            owner = record.filters.get('owner_space') or (
                (ctx.agent_space_name() if ctx.agent_id else ctx.user_space_name()) if ctx else ''
            )
            scope = (account, owner)
            inputs.append((scope, max(1, len(record.text))))
        return inputs

    @staticmethod
    def _supports_batch_claim(outbox_store) -> bool:
        """Safely detect SQL-style batch claim support.

        Avoid ``hasattr``/``getattr(instance, ...)`` here because ``Mock()``
        fabricates arbitrary attributes, which would incorrectly route tests
        through the batch-claim path.
        """
        instance_values = getattr(outbox_store, "__dict__", {})
        if "supports_batch_claim" in instance_values:
            return instance_values["supports_batch_claim"] is True
        return getattr(type(outbox_store), "supports_batch_claim", False) is True

    @staticmethod
    def _enforces_predecessor_order(outbox_store) -> bool:
        instance_values = getattr(outbox_store, "__dict__", {})
        if "enforces_predecessor_order" in instance_values:
            return instance_values["enforces_predecessor_order"] is True
        return getattr(type(outbox_store), "enforces_predecessor_order", False) is True

    @staticmethod
    def _supports_liveness_check(outbox_store) -> bool:
        """Safely detect is_event_current support.

        Uses the same class/instance flag pattern as _supports_batch_claim
        to avoid false positives with Mock().
        """
        return callable(getattr(type(outbox_store), "is_event_current", None))

    @staticmethod
    def _processing_lock(outbox_store, node_uri: str):
        lock = getattr(type(outbox_store), "processing_lock", None)
        if callable(lock):
            return outbox_store.processing_lock(node_uri)
        return nullcontext()

    @staticmethod
    def _ensure_processing_owned(outbox_store, event, node_uri):
        if callable(getattr(type(outbox_store), "ensure_processing_owned", None)):
            outbox_store.ensure_processing_owned(event, node_uri)

    def _projection_owner(self, store, event, uri):
        check = getattr(type(store), "ensure_processing_owned", None)
        return projection_owner(lambda: check(store, event, uri)) if callable(check) else nullcontext()

    @staticmethod
    def _is_upsert_event(event: OutboxEvent) -> bool:
        return event.event_type in {"UPSERT_CONTEXT", "UPSERT_DIRECTORY"}

    @staticmethod
    def _event_is_current(outbox_store, event: OutboxEvent, node_uri: str) -> bool:
        """Call one- or two-argument liveness implementations safely."""

        method = getattr(outbox_store, "is_event_current")
        try:
            signature = inspect.signature(method)
        except (TypeError, ValueError):
            # Some extension-backed callables do not expose a signature.
            return bool(method(event.event_id))
        try:
            signature.bind(event.event_id, node_uri)
        except TypeError:
            return bool(method(event.event_id))
        return bool(method(event.event_id, node_uri))

    def _rollback_stale_upsert(
        self,
        event: OutboxEvent,
        outbox_store,
        ctx: RequestContext | None,
    ) -> None:
        """Delete vector records and directory nodes for a tombstoned event.

        Called after the post-upsert tombstone check detects that the event
        was deleted by move_node.  Both UPSERT_CONTEXT and UPSERT_DIRECTORY
        store their actual record IDs in event.payload["records"], so rollback
        is reliable even after move_node has relocated the source URI.

        For UPSERT_DIRECTORY, also deletes the directory summary context_nodes
        that the handler wrote back to ContextFS during processing.  If
        delete_node fails for a transient reason, a DELETE_CONTEXT event is
        emitted so the normal worker loop eventually cleans it up — because
        the original outbox row was already removed by move_node, a simple
        retry would silently match 0 rows.
        """
        records_data = event.payload.get("records", [])
        ids = [r["id"] for r in records_data if "id" in r]

        self._ensure_processing_owned(outbox_store, event, event.uri)
        if ids and self._projection is not None:
            with self._projection_owner(outbox_store, event, event.uri):
                self._projection.delete(ids, account_id=_extract_account_id(event.uri))
                self._ensure_processing_owned(outbox_store, event, event.uri)
                self._delete_bm25(ids)
            logger.info(
                "Rolled back %d stale records for tombstoned event %s",
                len(ids), event.event_id,
            )

        # Delete stale directory summary nodes written during processing.
        written_dir_uris = event.payload.get("written_dir_uris", [])
        if written_dir_uris and self._fs:
            if ctx is None:
                logger.error(
                    "Cannot roll back stale directory nodes without request context: %s",
                    event.event_id,
                )
                return
            failed_uris: list[str] = []
            for dir_uri in written_dir_uris:
                try:
                    self._fs.delete_node(dir_uri, ctx)
                except NodeNotFoundError:
                    logger.debug(
                        "Stale dir node %s already gone", dir_uri,
                    )
                except Exception:
                    logger.warning(
                        "Failed to delete stale dir node %s, "
                        "will emit cleanup event",
                        dir_uri, exc_info=True,
                    )
                    failed_uris.append(dir_uri)

            # Emit DELETE_CONTEXT events for URIs we couldn't clean up.
            # The original outbox row is gone (tombstoned by move_node),
            # so increment_retry would match 0 rows and never retry.
            if failed_uris and hasattr(outbox_store, "register_delete"):
                for dir_uri in failed_uris:
                    try:
                        outbox_store.register_delete(dir_uri, ctx)
                        logger.info(
                            "Emitted cleanup DELETE for stale dir node %s",
                            dir_uri,
                        )
                    except Exception:
                        logger.error(
                            "Failed to emit cleanup event for %s, "
                            "stale node may persist",
                            dir_uri, exc_info=True,
                        )

            logger.info(
                "Rolled back %d/%d stale directory nodes for tombstoned event %s",
                len(written_dir_uris) - len(failed_uris),
                len(written_dir_uris),
                event.event_id,
            )

    def _process_claimed_events(
        self,
        claimed_events: list[tuple[str, OutboxEvent]],
        outbox_store,
        stats: dict,
        worker_id: str = "default",
    ) -> None:
        """Process already-claimed events and update acknowledgement state."""
        for node_uri, event in claimed_events:
            # Old/custom claim implementations may not honor exclusions. A
            # disabled feature is not a processing failure or a completed job.
            if event.event_type == "PROJECT_GRAPH" and self._edge_projection_store is None:
                outbox_store.release(event, node_uri)
                stats["skipped"] += 1
                continue
            if (event.event_type == "EXTRACT_AGENT_MEMORY"
                    and self._has_real_method(outbox_store, "claim_agent_event")):
                self._process_agent_claim(event, outbox_store, stats, worker_id)
                continue
            stats["processed"] += 1
            lock_stack = ExitStack()
            try:
                lock_stack.enter_context(
                    self._processing_lock(outbox_store, node_uri)
                )
            except (AccountFenceBusyError, InactiveAccountError):
                stats["skipped"] += 1
                continue
            except Exception as exc:
                logger.error(
                    "Failed to acquire processing lock for event %s: %s",
                    event.event_id,
                    exc,
                )
                failure_result = WorkerResult(
                    event_id=event.event_id,
                    success=False,
                    error_message=str(exc),
                )
                self._handle_processing_result(
                    event, node_uri, outbox_store, failure_result, stats
                )
                continue
            with lock_stack:
                self._process_claimed_event(node_uri, event, outbox_store, stats)

    def _process_agent_claim(self, event, outbox_store, stats, worker_id) -> None:
        try:
            with outbox_store.claim_agent_event(event, worker_id) as acquired:
                if acquired:
                    stats["processed"] += 1
                    self._process_claimed_event(event.uri, event, outbox_store, stats)
                else:
                    stats["skipped"] += 1
        except Exception:
            logger.exception("Agent extraction claim failed: %s", event.event_id)

    def _process_claimed_event(
        self,
        node_uri: str,
        event: OutboxEvent,
        outbox_store,
        stats: dict,
    ) -> None:
        """Process and acknowledge one event while its URI lock is held."""

        try:
            self._ensure_processing_owned(outbox_store, event, node_uri)
        except Exception:
            logger.info("Event %s awaits its current claim owner", event.event_id, exc_info=True)
            stats["skipped"] += 1
            return

        # Tombstone check: if move_node deleted this event between
        # claim_batch and here, skip processing to avoid writing stale
        # vectors at the old URI.  DB errors propagate so we don't
        # accidentally skip legitimate events.
        if (
            self._is_upsert_event(event)
            and self._supports_liveness_check(outbox_store)
        ):
            try:
                current = self._event_is_current(outbox_store, event, node_uri)
            except Exception:
                # DB unavailable — cannot determine liveness.
                # Proceed with processing; the event is still in
                # memory and the worst case is a duplicate upsert.
                logger.warning(
                    "Liveness check failed for %s, proceeding",
                    event.event_id, exc_info=True,
                )
                current = True
            if not current:
                logger.info(
                    "Event %s no longer in outbox (tombstoned), skipping",
                    event.event_id,
                )
                stats["skipped"] += 1
                return

        try:
            ctx = self._build_request_context(event)
            with self._projection_owner(outbox_store, event, node_uri):
                result = self.process_event(event, ctx)

            # Post-upsert tombstone check: close the race where
            # move_node deleted this event *after* the pre-check
            # returned True but *before* the upsert finished.
            # On DB error, treat the event as failed so it retries
            # rather than silently acking potentially stale vectors.
            if (
                result.success
                and self._is_upsert_event(event)
                and self._supports_liveness_check(outbox_store)
            ):
                try:
                    current = self._event_is_current(outbox_store, event, node_uri)
                except Exception:
                    logger.warning(
                        "Post-upsert liveness check failed for %s, "
                        "treating as failure to retry",
                        event.event_id, exc_info=True,
                    )
                    # Re-raise so the event goes through the failure
                    # path (retry or DLQ) instead of being acked.
                    raise
                if not current:
                    self._rollback_stale_upsert(event, outbox_store, ctx)
                    result = WorkerResult(
                        event_id=event.event_id,
                        success=True,
                        records_upserted=0,
                    )
                    logger.info(
                        "Event %s tombstoned after upsert, rolled back",
                        event.event_id,
                    )

            self._handle_processing_result(
                event, node_uri, outbox_store, result, stats
            )
        except Exception as e:
            logger.error(
                "Exception processing event %s: %s",
                event.event_id, e, exc_info=True
            )
            failure_result = WorkerResult(
                event_id=event.event_id,
                success=False,
                error_message=str(e),
            )
            self._handle_processing_result(
                event, node_uri, outbox_store, failure_result, stats
            )

    def _process_upsert_batch(self, batch, outbox_store, stats: dict) -> None:
        projection = self._projection
        assert projection is not None
        try:
            all_records = []
            boundaries = []
            inputs = []
            for event, _, records in batch:
                boundaries.append(len(all_records))
                all_records.extend(records)
                inputs.extend(self._embedding_scope_inputs(event, records))
            scope_weights = embedding_scope_weights(inputs)

            bucket, bucket_token = push_bucket()
            try:
                with (
                    _worker_usage_scope(None, "outbox_embed"),
                    distributed_usage_scope(scope_weights, inputs=inputs),
                ):
                    all_embeddings = projection.embed(all_records)
            finally:
                pop_bucket(bucket_token)
                tracker = getattr(self._embedder, "token_tracker", None)
                if tracker and hasattr(tracker, "record_scoped_embed_distribution"):
                    tracker.record_scoped_embed_distribution(
                        bucket.embed_tokens,
                        bucket.embed_calls,
                        scope_weights,
                    )
            for idx, (event, node_uri, records) in enumerate(batch):
                stats["processed"] += 1
                start = boundaries[idx]
                embeddings = all_embeddings[start : start + len(records)]
                augmented = self._augment_with_embeddings(records, embeddings)
                try:
                    self._ensure_processing_owned(outbox_store, event, node_uri)
                    with self._projection_owner(outbox_store, event, node_uri):
                        can_publish = self._publish_context_records(
                            event, records, augmented,
                            confirm_ownership=lambda: self._ensure_processing_owned(outbox_store, event, node_uri),
                        )
                    result = WorkerResult(
                        event_id=event.event_id,
                        success=True,
                        records_upserted=len(records) if can_publish else 0,
                    )
                    if self._supports_liveness_check(outbox_store):
                        current = self._event_is_current(
                            outbox_store,
                            event,
                            node_uri,
                        )
                        if not current:
                            self._rollback_stale_upsert(
                                event,
                                outbox_store,
                                self._build_request_context(event),
                            )
                            result = WorkerResult(
                                event_id=event.event_id,
                                success=True,
                                records_upserted=0,
                            )
                    self._handle_processing_result(event, node_uri, outbox_store, result, stats)
                    logger.info(
                        "Batch-embedded UPSERT_CONTEXT %s: %d records for %s",
                        event.event_id, len(records), event.uri,
                    )
                except Exception as exc:
                    logger.error("Upsert failed for %s: %s", event.event_id, exc)
                    failure = WorkerResult(
                        event_id=event.event_id,
                        success=False,
                        error_message=str(exc),
                    )
                    self._handle_processing_result(
                        event, node_uri, outbox_store, failure, stats
                    )
        except Exception as exc:
            logger.error("Batch embedding failed: %s", exc, exc_info=True)
            for event, node_uri, _ in batch:
                stats["processed"] += 1
                failure = WorkerResult(
                    event_id=event.event_id,
                    success=False,
                    error_message=str(exc),
                )
                self._handle_processing_result(event, node_uri, outbox_store, failure, stats)

    def excluded_event_types(self) -> list[str]:
        """Events this worker leaves for a handler that can process them."""
        excluded = ["EXTRACT_AGENT_MEMORY"] if self._agent_memory_handler is None else []
        if self._feedback_handler is None:
            excluded.append("ASSESS_TRACE")
        if self._dreaming is None:
            excluded.append("DREAM_MEMORY")
        if self._edge_projection_store is None:
            excluded.append("PROJECT_GRAPH")
        if self._utility_rebuild_handler is None:
            excluded.append("REBUILD_UTILITY")
        return excluded

    def sweep_dreaming(self, account_ids):
        if self._dreaming is not None:
            self._dreaming.sweep(account_ids)

    def run_once(
        self,
        outbox_store,
        account_ids: list[str],
        worker_id: str = "default",
        pending_events: list[tuple[str, OutboxEvent]] | None = None,
    ) -> dict:
        # Context-local state is reset even on errors and cannot suppress a
        # future retry, another worker, or a concurrent polling context.
        token = self._graph_poll_accounts.set(set())
        try:
            return self._run_once(outbox_store, account_ids, worker_id, pending_events)
        finally:
            self._graph_poll_accounts.reset(token)

    def _run_once(
        self,
        outbox_store,  # OutboxStore type, avoid import to prevent circular dependency
        account_ids: list[str],
        worker_id: str = "default",
        pending_events: list[tuple[str, OutboxEvent]] | None = None,
    ) -> dict:
        """Single polling cycle: scan → process → ack/retry/dlq.

        Call this from a scheduler (e.g., APScheduler, cron, or asyncio loop).

        Args:
            outbox_store: OutboxStore instance with list_pending/mark_done/etc.
            account_ids: List of account IDs to scan
            worker_id: Unique identifier for this worker (for distributed locking)

        Returns:
            Dict with counts: processed / succeeded / failed / moved_to_dlq / skipped
        """
        stats = {"processed": 0, "succeeded": 0, "failed": 0, "moved_to_dlq": 0, "skipped": 0}
        excluded_types = self.excluded_event_types()
        if self._has_real_method(outbox_store, "worker_accepts_account"):
            account_ids = [account for account in account_ids if outbox_store.worker_accepts_account(account)]
        eligible_events = pending_events
        if pending_events is not None and self._has_real_method(outbox_store, "filter_pending_for_worker"):
            eligible_events = outbox_store.filter_pending_for_worker(pending_events)

        # Fast path: SQL outbox with batch-claim support
        if self._supports_batch_claim(outbox_store):
            remaining = ({event.event_id for _, event in eligible_events}
                         if eligible_events is not None else None)
            accounts = set(account_ids)
            while remaining is None or remaining:
                try:
                    scoped = {"event_ids": list(remaining)} if remaining is not None else {}
                    claimed_events = outbox_store.claim_batch(
                        worker_id=worker_id, exclude_event_types=excluded_types, **scoped,
                    )
                except Exception as e:
                    logger.error("Failed to claim pending events: %s", e)
                    return stats
                if not claimed_events:
                    break
                self._process_claimed_events(claimed_events, outbox_store, stats, worker_id)
                for node_uri, event in claimed_events:
                    ctx = self._build_request_context(event)
                    if ctx is not None:
                        accounts.add(ctx.account_id)
                if remaining is None:
                    break
                completed = {event.event_id for _, event in claimed_events}
                if not remaining.intersection(completed):
                    break
                remaining.difference_update(completed)
            if pending_events is not None:
                outstanding = outbox_store.list_pending_events(
                    [(uri, event.event_id) for uri, event in pending_events
                     if event.event_type not in excluded_types])
                pending_count = sum(event.event_type not in excluded_types for _, event in outstanding)
                if pending_count:
                    stats["pending"] = pending_count
                    stats["deferred"] = True
            self._drain_graph(accounts,stats)
            return stats

        # Collect all pending events across accounts, grouped by type.
        self._drain_graph(account_ids, stats)
        ordered_polling = self._enforces_predecessor_order(outbox_store)
        batch_size = max(1, self._config.processing_batch_size)
        remaining_pending = eligible_events
        unique_accounts = list(dict.fromkeys(account_ids))
        capped_polling = remaining_pending is None and self._has_real_method(outbox_store, "list_pending_for_worker")
        cutoff_seq = outbox_store.current_max_seq(unique_accounts) if ordered_polling and remaining_pending is None and callable(getattr(type(outbox_store), "current_max_seq", None)) else None
        completed_ids, pass_index = set(), 0
        unsettled_by_account = {}
        while True:
            scanned = {}
            if remaining_pending is not None:
                all_pending = list(remaining_pending)
            else:
                all_pending, queues = [], []
                for account_id in (unique_accounts if ordered_polling else account_ids):
                    try:
                        if capped_polling:
                            pending = outbox_store.list_pending_for_worker(
                                account_id, max_seq=cutoff_seq, exclude_event_types=excluded_types,
                                exclude_event_ids=unsettled_by_account.get(account_id),
                            )
                            scanned[account_id] = pending
                        else:
                            pending = outbox_store.list_pending(account_id, max_seq=cutoff_seq) if cutoff_seq is not None else outbox_store.list_pending(account_id)
                    except Exception as e:
                        logger.error("Failed to list pending events for %s: %s", account_id, e)
                        continue
                    if not ordered_polling:
                        all_pending.extend(pending)
                        continue
                    filtered = [item for item in pending if item[1].event_id not in completed_ids]
                    if pass_index == 0:
                        all_pending.extend(item for item in filtered if item[1].event_type in excluded_types)
                    actionable = [item for item in filtered if item[1].event_type not in excluded_types]
                    if actionable:
                        queues.append(actionable)
                if ordered_polling and queues:
                    active, idx = queues, 0
                    while len(active) > 1:
                        all_pending.extend(q[idx] for q in active)
                        idx += 1
                        active = [q for q in active if idx < len(q)]
                    if active:
                        all_pending.extend(active[0][idx:])
            if not all_pending:
                break
            prev_settled, prev_skipped = stats["succeeded"] + stats["moved_to_dlq"], stats["skipped"]
            if remaining_pending is not None and self._has_real_method(outbox_store, "worker_batches"):
                batches = outbox_store.worker_batches(all_pending, batch_size)
            else:
                batches = (all_pending[start:start + batch_size] for start in range(0, len(all_pending), batch_size))
            for batch in batches:
                with ExitStack() as processing_stack:
                    self._process_pending_events(batch, outbox_store, stats, worker_id, excluded_types, processing_stack)
            if capped_polling:
                for account_id, pending in scanned.items():
                    unsettled_by_account.setdefault(account_id, []).extend(
                        event.event_id for _, event in pending if event.status not in ("DONE", "FAILED")
                    )
                continue
            if not ordered_polling or (stats["succeeded"] + stats["moved_to_dlq"]) <= prev_settled:
                break
            completed_ids.update(ev.event_id for _, ev in all_pending if ev.status in ("DONE", "FAILED"))
            if remaining_pending is not None:
                actionable_refs = [(u, e.event_id) for u, e in remaining_pending if e.event_type not in excluded_types]
                if actionable_refs and callable(getattr(type(outbox_store), "list_pending_events", None)):
                    still_ids = {ev.event_id for _, ev in outbox_store.list_pending_events(actionable_refs)}
                    next_pending = [(u, e) for u, e in remaining_pending if e.event_id in still_ids and e.event_id not in completed_ids]
                else:
                    next_pending = [(u, e) for u, e in remaining_pending if e.event_id not in completed_ids and e.event_type not in excluded_types]
                if not next_pending:
                    break
                stats["skipped"] = max(prev_skipped, stats["skipped"] - len(next_pending))
                remaining_pending = next_pending
            pass_index += 1
        if ordered_polling:
            pending_count = 0
            if pending_events is not None and callable(getattr(type(outbox_store), "list_pending_events", None)):
                outstanding = outbox_store.list_pending_events([(uri, ev.event_id) for uri, ev in pending_events if ev.event_type not in excluded_types])
                pending_count = sum(ev.event_type not in excluded_types for _, ev in outstanding)
            elif pending_events is None and callable(getattr(type(outbox_store), "count_unfinished", None)):
                for account_id in unique_accounts:
                    try:
                        counts = outbox_store.count_unfinished(account_id, exclude_event_types=excluded_types)
                        pending_count += int(counts.get("pending", 0)) + int(counts.get("processing", 0))
                    except Exception:
                        pass
            if pending_count:
                stats["pending"], stats["deferred"] = pending_count, True
        return stats

    def _process_pending_events(self, all_pending, outbox_store, stats, worker_id, excluded_types, processing_stack):
        # Phase 1: Batch-embed all UPSERT_CONTEXT events
        upsert_batch: list[tuple[OutboxEvent, str, list[IndexRecord]]] = []
        other_events: list[tuple[OutboxEvent, str]] = []

        for node_uri, event in all_pending:
            if event.event_type in excluded_types:
                stats["skipped"] += 1
                continue
            if (event.event_type == "EXTRACT_AGENT_MEMORY"
                    and self._has_real_method(outbox_store, "claim_agent_event")):
                self._process_agent_claim(event, outbox_store, stats, worker_id)
                continue
            if self._has_real_method(outbox_store, "claim_processing_event"):
                event_stack = ExitStack()
                try:
                    acquired = event_stack.enter_context(
                        outbox_store.claim_processing_event(event, node_uri, worker_id)
                    )
                except (TimeoutError, AccountFenceBusyError, InactiveAccountError):
                    event_stack.close()
                    stats["skipped"] += 1
                    continue
                except Exception:
                    event_stack.close()
                    logger.exception("Failed to claim event %s under its URI lease", event.event_id)
                    stats["failed"] += 1
                    continue
                if acquired:
                    processing_stack.enter_context(event_stack)
                else:
                    event_stack.close()
            else:
                acquired = outbox_store.try_acquire(event, node_uri, worker_id)
            if not acquired:
                stats["skipped"] += 1
                continue

            if (
                self._is_upsert_event(event)
                and self._supports_liveness_check(outbox_store)
            ):
                try:
                    current = self._event_is_current(outbox_store, event, node_uri)
                except Exception as exc:
                    logger.warning(
                        "Pre-upsert liveness check failed for %s",
                        event.event_id,
                        exc_info=True,
                    )
                    failure_result = WorkerResult(
                        event_id=event.event_id,
                        success=False,
                        error_message=str(exc),
                    )
                    stats["processed"] += 1
                    self._handle_processing_result(
                        event,
                        node_uri,
                        outbox_store,
                        failure_result,
                        stats,
                    )
                    continue
                if not current:
                    try:
                        outbox_store.release(event, node_uri)
                    except Exception:
                        logger.debug(
                            "Stale event lock was already removed for %s",
                            event.event_id,
                            exc_info=True,
                        )
                    stats["skipped"] += 1
                    continue

            if (
                self._projection is not None
                and self._projection.has_embeddings
                and event.event_type == "UPSERT_CONTEXT"
                and event.payload.get("agent_memory_version") != 1
            ):
                try:
                    records = self._current_projection_records(event, self._extract_records(event))
                    from index.evidence_projection import requires_source_guard
                    if requires_source_guard(records):
                        other_events.append((event, node_uri))
                    elif records:
                        upsert_batch.append((event, node_uri, records))
                    else:
                        # Empty records — mark as succeeded immediately
                        outbox_store.mark_done(event, node_uri)
                        stats["processed"] += 1
                        stats["succeeded"] += 1
                except Exception as e:
                    logger.error("Failed to extract records for %s: %s", event.event_id, e)
                    failure_result = WorkerResult(event_id=event.event_id, success=False, error_message=str(e))
                    self._handle_processing_result(event, node_uri, outbox_store, failure_result, stats)
            else:
                other_events.append((event, node_uri))

        # Preserve one provider batch while distributing both usage and billing dark-ledger
        # embed tokens proportionally by owner via distributed_usage_scope.
        if upsert_batch:
            self._process_upsert_batch(upsert_batch, outbox_store, stats)

        # Phase 2: Process events that use the individual event path
        for event, node_uri in other_events:
            stats["processed"] += 1
            try:
                self._ensure_processing_owned(outbox_store, event, node_uri)
                ctx = self._build_request_context(event)
                with self._projection_owner(outbox_store, event, node_uri):
                    result = self.process_event(event, ctx)
                self._ensure_processing_owned(outbox_store, event, node_uri)
                if (
                    result.success
                    and self._is_upsert_event(event)
                    and self._supports_liveness_check(outbox_store)
                ):
                    current = self._event_is_current(outbox_store, event, node_uri)
                    if not current:
                        self._rollback_stale_upsert(
                            event,
                            outbox_store,
                            ctx,
                        )
                        result = WorkerResult(
                            event_id=event.event_id,
                            success=True,
                            records_upserted=0,
                        )
                self._handle_processing_result(event, node_uri, outbox_store, result, stats)
            except Exception as e:
                logger.error("Exception processing event %s: %s", event.event_id, e, exc_info=True)
                failure_result = WorkerResult(event_id=event.event_id, success=False, error_message=str(e))
                self._handle_processing_result(event, node_uri, outbox_store, failure_result, stats)

        return stats


def create_upsert_event(
    uri: str,
    records: list[IndexRecord],
) -> OutboxEvent:
    """Create an UPSERT_CONTEXT OutboxEvent.

    Utility function for write-path to create events.

    Args:
        uri: ContextNode URI
        records: IndexRecords to upsert

    Returns:
        OutboxEvent ready for serialization
    """
    # Serialize IndexRecords to dict for JSON storage
    records_data = [
        {
            "id": r.id,
            "uri": r.uri,
            "level": r.level,
            "text": r.text,
            "filters": r.filters,
            "metadata": r.metadata,
        }
        for r in records
    ]

    return OutboxEvent(
        event_id=str(uuid.uuid4()),
        event_type="UPSERT_CONTEXT",
        uri=uri,
        payload={
            "uri": uri,
            "records": records_data,
        },
        status="PENDING",
        retry_count=0,
    )
