# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Service API layer - write operations for ContextEngine.

This is the ONLY layer where RequestContext is mandatory and account_id is injected.
All external calls must provide a RequestContext for multi-tenant isolation.

Note: dev branch is WRITE-ONLY. Read operations (ReadAPI) are in phase1 branch.
See CLAUDE.md §7 for tool interface spec and §8 for multi-tenant rules.
"""

import threading
import uuid
from contextlib import nullcontext
from copy import copy, deepcopy
from dataclasses import asdict, replace
from datetime import datetime
from providers.llm_observation import correlate_extraction_calls

from typing import Optional, Protocol

from commit import CandidatePipeline, ContextWriter, OutboxStore
from commit.context_writer import ArchivePreparationRequired
from commit.write_receipts import WriteDeadlineExceededError, WriteNotStartedError, receipt_plan
from core.errors import (
    ConcurrentModificationError, ExtractionBudgetError, ExtractionIncompleteError, MemoryCardFormatError,
    OperationDeadlineExceededError, WriteRejectedBeforePersistenceError,
)
from core.evidence_query import MessageEvidenceResult
from core.interfaces import LLM, CandidateExtractor, ContextFS
from core.logging_config import get_logger
from core.model_stage import stage_digest
from core.models import CandidateMemory, RequestContext, WritePlan
from providers.token_tracker import UsagePersistenceError
from core.operation_deadline import check_deadline, remaining_seconds
from service.fast_resume import FastCommitInterrupted, FastCommitReceipt, FastPartRejected, accumulate_commit_writes
from extraction.prefetch import ProfileBudgetError
from extraction import Extractor
from extraction.node_processing import NodeProcessor, NodeProcessingPartialError, serialized_topics, topic_directory_scope
from retrieval.evidence_selector import FATAL_READ_ERRORS
from retrieval.trace import collect_search_spans, search_phase, search_phase_metrics

logger = get_logger(__name__)


def _commit_result(archive_id, extracted_count, filtered_count, candidate_count, plans):
    writes_completed = sum(1 for p in plans if p.action != "skip")
    writes_skipped = sum(1 for p in plans if p.action == "skip")
    writes_failed = candidate_count - writes_completed - writes_skipped

    return {
        "archive_id": archive_id,
        "candidates_extracted": extracted_count,
        "candidates_filtered": filtered_count,
        "writes_completed": writes_completed,
        "writes_skipped": writes_skipped,
        "writes_failed": writes_failed,
        "plans": [
            {
                "action": p.action,
                "target_uri": p.target_uri,
                "merged_fields": p.merged_fields,
            }
            for p in plans
        ],
    }


class MemoryWriteAPI:
    """Public API for memory write operations.

    All methods enforce multi-tenant isolation via RequestContext.
    Writes are orchestrated through the commit pipeline:
    1. Extract candidates via CandidateExtractor
    2. Plan write actions via MergePolicy
    3. Build ContextNode via ArchiveBuilder
    4. Write to storage via ContextFS
    5. Register OutboxEvents for async indexing
    """

    def __init__(
        self,
        fs: ContextFS,
        llm: LLM,
        outbox_store: Optional[OutboxStore] = None,
        schema_registry=None,
        vector_index=None,
        embedder=None,
        uri_resolver=None,
internal_tool_usage_tracker=None,
        extraction_mode: str = "eager",
        directory_summary_enabled: bool = True,
        source_occurrence_reconciliation_enabled: bool = False,
        card_format_enabled: bool = False,
        dual_pass_enabled: bool = False,
        node_processing_enabled: bool = False,
        graph_enabled: bool = False,
        relation_store=None,
        relation_candidate_service=None,
        extraction_engine: str = "llm",
        deterministic_config=None,
        decision_client=None,
    ):
        """Initialize the API with required dependencies.

        Args:
            fs: ContextFS implementation for persisting nodes
            llm: LLM instance for extraction
            outbox_store: OutboxStore for registering index events (optional)
            schema_registry: SchemaRegistry for dynamic tool generation (auto-created if None)
            vector_index: Optional VectorIndex for prefetching existing memories
            embedder: Optional Embedder for prefetching existing memories
            uri_resolver: Optional URIResolver for prefetching existing memories
internal_tool_usage_tracker: Optional tracker for oGMem internal tool calls
            extraction_mode: Extraction mode — "eager", "lazy", or "fast". Defaults to "eager".
            directory_summary_enabled: Whether to register directory summary events
        """
        self._decision_client = decision_client
        self._fs = fs
        self._llm = llm
        self._outbox_store = outbox_store
        self._vector_index = vector_index
        self._embedder = embedder
        self._uri_resolver = uri_resolver
        self._internal_tool_usage_tracker = internal_tool_usage_tracker
        self._extraction_mode = extraction_mode
        if extraction_engine not in {"llm", "deterministic"}:
            raise ValueError("extraction_engine must be llm or deterministic")
        from extraction.deterministic.nlp import DeterministicConfig
        self._extraction_engine = extraction_engine
        self._deterministic_config = deterministic_config or DeterministicConfig()
        self._deterministic_extractors = {}
        if type(source_occurrence_reconciliation_enabled) is not bool:
            raise ValueError("source_occurrence_reconciliation_enabled must be a boolean")
        self._source_occurrence_reconciliation_enabled = source_occurrence_reconciliation_enabled
        self._card_format_enabled = card_format_enabled
        self._fast_extraction = extraction_engine == "llm" and extraction_mode == "fast"
        self._dual_pass_enabled = dual_pass_enabled and not self._fast_extraction
        self._node_processing_enabled = node_processing_enabled and not self._fast_extraction
        self._graph_enabled = graph_enabled
        self._defer_semantic = (
            not graph_enabled and getattr(fs, "dreaming_enabled", False) is True
            and callable(getattr(type(fs), "dreaming_candidates", None))
        )
        self._relation_store = relation_store
        self._relation_candidate_service = relation_candidate_service
        if graph_enabled and relation_store is None:
            raise ValueError("Graph ingestion requires canonical relation storage")

        # Auto-create SchemaRegistry if not provided
        if schema_registry is None:
            from extraction.schemas.registry import SchemaRegistry
            schema_registry = SchemaRegistry()
        self._schema_registry = schema_registry

        # Initialize write components
        from commit.identity_resolver import MemoryIdentityResolver
        from commit.policy_router import PolicyRouter
        from core.uri_resolver import URIResolver
        write_uris = uri_resolver or URIResolver(schema_registry)
        policy_router = PolicyRouter(fs, registry=schema_registry, uri_resolver=write_uris)
        from commit.archive_builder import ArchiveBuilder

        dreaming_enabled = getattr(fs, "dreaming_enabled", False) is True
        self._writer = ContextWriter(
            fs,
            llm=self._llm,
            outbox_store=outbox_store,
            policy_router=policy_router,
            archive_builder=ArchiveBuilder(self._llm, schema_registry=schema_registry,
                                          card_format_enabled=card_format_enabled,
                                          dreaming_enabled=dreaming_enabled),
            directory_summary_enabled=directory_summary_enabled,
            identity_resolver=MemoryIdentityResolver(
                fs, write_uris, schema_registry=schema_registry, policy_router=policy_router,
            ),
        )
        self._fast_writer = None
        if self._fast_extraction:
            self._fast_writer = copy(self._writer)
            self._fast_writer._archive_builder = ArchiveBuilder(
                self._llm, schema_registry=schema_registry, card_format_enabled=card_format_enabled,
                allow_model_merge=False,
                dreaming_enabled=dreaming_enabled,
            )
            self._fast_writer._directory_summary_enabled = False
        self._pipeline = CandidatePipeline(allow_session_summary=self._fast_extraction)
        self._pipeline.set_extractors(self._create_extractors())
        self._tasks: dict[str, dict] = {}
        self._tasks_lock = threading.Lock()

    @property
    def _session_writer(self):
        return self._fast_writer or self._writer

    def fast_source_parts(self, messages, checkpoint, session_time, session_summary, tool_stats_text):
        """Freeze oversized semantic slices independently of the original archive."""
        if checkpoint.record is None and self._fast_extraction:
            journal, slot = checkpoint.journal, checkpoint.slot
            extractor = self._fast_extractor
            ctx = getattr(journal, "ctx", None)

            def range_tree(key, batch, part=None, bound=None):
                stored = journal.batch.get("fast_source_ranges", {}).get(key)
                if stored is None and key not in journal.batch.get("slots", {}):
                    required = extractor.profile_context(ctx)
                    if bound is None or required:
                        stored = extractor.source_ranges(messages, session_time, session_summary, tool_stats_text,
                                                         required=required, bound=bound, batch=batch)
                        if stored:
                            journal.mutate(lambda data: data.setdefault("fast_source_ranges", {}).update({key: stored}))
                if stored:
                    for index, (child, source) in enumerate(extractor.source_parts(messages, stored, parent=part)):
                        yield from range_tree(f"{key}/{index}", child, source, stored[index])
                else:
                    yield key, batch, part

            yield from range_tree(slot, messages)
            return
        yield checkpoint.slot, messages, None

    def _create_extractors(self) -> list[CandidateExtractor]:
        """Create default extractors for the pipeline.

        Returns:
            List of CandidateExtractor instances (single tool-use Extractor)
        """
        if self._fast_extraction:
            from extraction.fast import FastExtractor

            self._fast_extractor = FastExtractor(
                self._llm,
                schema_registry=self._schema_registry,
                fs=self._fs,
                vector_index=self._vector_index,
                embedder=self._embedder,
                uri_resolver=self._writer._identity_resolver.uris,
                activation_enabled=self._graph_enabled,
                card_format_enabled=self._card_format_enabled,
            )
            return [self._fast_extractor]
        try:
            from extraction.prompts import PromptManager
            pm = PromptManager()
            return [Extractor(
                self._llm,
                decision_client=self._decision_client,
                prompt_manager=pm,
                mode=self._extraction_mode,
                source_occurrence_reconciliation_enabled=self._source_occurrence_reconciliation_enabled,
                defer_semantic=self._defer_semantic,
                dual_pass_enabled=self._dual_pass_enabled,
                node_processing_enabled=self._node_processing_enabled,
                schema_registry=self._schema_registry,
                fs=self._fs,
                vector_index=self._vector_index,
                embedder=self._embedder,
                uri_resolver=self._uri_resolver,
                internal_tool_usage_tracker=self._internal_tool_usage_tracker,
                occurrence_update_eligible=lambda candidate: bool(
                    self._writer._identity_resolver
                    and self._writer._identity_resolver.handles(candidate)
                ),
                activation_enabled=self._graph_enabled,
            )]
        except Exception:
            # Fall back to default prompt construction if the template system is unavailable.
            return [Extractor(
                self._llm,
                decision_client=self._decision_client,
                mode=self._extraction_mode,
                source_occurrence_reconciliation_enabled=self._source_occurrence_reconciliation_enabled,
                defer_semantic=self._defer_semantic,
                dual_pass_enabled=self._dual_pass_enabled,
                node_processing_enabled=self._node_processing_enabled,
                schema_registry=self._schema_registry,
                fs=self._fs,
                vector_index=self._vector_index,
                embedder=self._embedder,
                uri_resolver=self._uri_resolver,
                internal_tool_usage_tracker=self._internal_tool_usage_tracker,
                occurrence_update_eligible=lambda candidate: bool(
                    self._writer._identity_resolver
                    and self._writer._identity_resolver.handles(candidate)
                ),
                activation_enabled=self._graph_enabled,
            )]

    @serialized_topics
    @correlate_extraction_calls
    def commit_session(
        self,
        messages: list[dict],
        ctx: RequestContext,
        confidence_threshold: float = 0.5,
        wait: bool = True,
        session_time=None,
        session_summary: str = "",
        tool_stats_text: str = "",
        archive_id: str | None = None,
        candidate_checkpoint=None,
        before_write=None,
        *,
        publication_scope=None,
        fast_source_part=None,
        resume_id: str | None = None,
        _on_fast_write_start=None,
        _fast_pending=None,
    ) -> dict:
        """Commit a conversation session to memory.

        This is the main entry point for writing memories.
        Extracts candidates from messages, filters by confidence,
        and writes to storage.

        Args:
            messages: List of message dicts with "role" and "content"
                      Example: [{"role": "user", "content": "..."}, ...]
            ctx: RequestContext for this operation
            confidence_threshold: Minimum confidence for writing (default 0.5)
            wait: If True, block until extraction completes (default).
                  If False, return immediately with task_id for async processing.
            session_time: Optional datetime for temporal resolution (defaults to now).
            session_summary: Optional summary of previously extracted content.
            tool_stats_text: Optional tool usage statistics text.
            archive_id: Optional archive_id for provenance tracking.
            resume_id: Receipt from FastCommitInterrupted. Resubmit the same messages and extraction options.

        Returns:
            Dict with write results:
            {
                "candidates_extracted": int,
                "candidates_filtered": int,
                "writes_completed": int,
                "writes_skipped": int,
                "writes_failed": int,
                "plans": list[WritePlan dict],
                "task_id": str (only if wait=False),
                "status": "processing" (only if wait=False)
            }
        """
        from service.deterministic_ingest import commit_deterministic, extraction_configuration
        from service.extraction_checkpoint import checkpoint_extraction_config
        frozen = (checkpoint_extraction_config(candidate_checkpoint)
                  if candidate_checkpoint is not None else extraction_configuration(self))
        if candidate_checkpoint is not None:
            from service.extraction_checkpoint import RecoveryNeedsConfirmationError

            checkpoint_archive_id = candidate_checkpoint.journal.batch["archive_id"]
            if archive_id is not None and archive_id != checkpoint_archive_id:
                raise RecoveryNeedsConfirmationError("archive_id differs from the extraction checkpoint")
            archive_id = checkpoint_archive_id
        if resume_id is not None and (not self._fast_extraction or candidate_checkpoint is not None or fast_source_part is not None):
            raise ValueError("resume_id requires a direct Fast commit")
        if archive_id is None and resume_id is None:
            from session.session_manager import generate_archive_id
            archive_id = generate_archive_id()

        if frozen["engine"] == "deterministic":
            extracted, filtered, candidate_count, plans, diagnostics = commit_deterministic(
                self, messages, ctx, frozen, checkpoint=candidate_checkpoint,
                before_write=before_write, confidence_threshold=confidence_threshold,
                archive_id=archive_id, publication_scope=publication_scope)
            result = _commit_result(archive_id, extracted, filtered, candidate_count, plans)
            result["evidence"] = diagnostics
            return self._complete_commit_result(result, wait)

        def signature(requested_time):
            return stage_digest([messages, confidence_threshold, str(requested_time), session_summary, tool_stats_text,
                                 self._card_format_enabled, self._graph_enabled])

        def commit_parts(receipt, effective_time):
            bounds, combined = receipt.bounds, receipt.result
            index = receipt.next_part
            parts = self._fast_extractor.source_parts(messages, bounds[index:])
            while index < len(bounds):
                batch, part = next(parts)
                publishing = False

                def begin_write():
                    nonlocal publishing
                    check_deadline()
                    if not publishing:
                        receipt.save("publishing")
                        check_deadline()
                    publishing = True

                try:
                    result = self.commit_session(
                        batch, ctx, confidence_threshold, session_time=effective_time,
                        session_summary=session_summary, tool_stats_text=tool_stats_text,
                        archive_id=combined["archive_id"], before_write=before_write, _on_fast_write_start=begin_write,
                        publication_scope=publication_scope, fast_source_part=part,
                        _fast_pending=receipt.pending)
                except FastCommitInterrupted:
                    raise
                except Exception as exc:
                    if isinstance(exc, ProfileBudgetError) and not publishing and receipt.pending is None:
                        try:
                            children = self._fast_extractor.source_ranges(
                                messages, effective_time, session_summary, tool_stats_text, bound=bounds[index],
                                batch=batch, required=exc.required)
                        except ExtractionBudgetError as budget_error:
                            raise FastCommitInterrupted(str(budget_error), receipt) from budget_error
                        if children:
                            receipt.refine(children)
                            parts = self._fast_extractor.source_parts(messages, bounds[index:], parent=part)
                            continue
                    if isinstance(exc, FastPartRejected):
                        receipt.pending = exc.pending
                        publishing = False
                    receipt.next_part = index
                    receipt.save("publishing" if publishing else "ready")
                    raise FastCommitInterrupted(str(exc), receipt) from exc
                receipt.complete_part(result)
                index = receipt.next_part
            return self._complete_commit_result(combined, wait)

        if resume_id is not None:
            receipt = FastCommitReceipt(self._fs, ctx, resume_id)
            with receipt.lock():
                receipt.load()
                if archive_id is not None and archive_id != receipt.result["archive_id"]:
                    raise ValueError("archive_id differs from the interrupted commit")
                legacy_time = receipt.session_time is None and receipt.signature == signature(None)
                if not legacy_time and receipt.signature != signature(session_time):
                    raise ValueError("Fast recovery messages or extraction options changed")
                if receipt.cursor_recovered:
                    receipt.save(receipt.state)
                if receipt.state == "completed":
                    return self._complete_commit_result(receipt.result, wait)
                if receipt.state != "ready":
                    raise FastCommitInterrupted("Fast write outcome requires confirmation", receipt)
                effective_time = datetime.fromisoformat(receipt.session_time) if receipt.session_time else session_time
                if effective_time is None:
                    raise ValueError("supply the original session_time for this older Fast receipt")
                receipt.session_time = effective_time.isoformat()
                return commit_parts(receipt, effective_time)

        fast_diagnostics: dict = {}

        def extract():
            thread_bound = getattr(type(self._fs), "requires_thread_bound_access", None)
            execution_options = {"parallel": False} if (
                self._fast_extraction or self._node_processing_enabled or remaining_seconds() is not None
                or callable(thread_bound) and thread_bound(self._fs)) else {}
            if self._fast_extraction:
                execution_options["extractor_options"] = {
                    "confidence_threshold": confidence_threshold,
                    "diagnostics": fast_diagnostics,
                }
                if fast_source_part is not None:
                    execution_options["extractor_options"]["source_part"] = fast_source_part
            return self._pipeline.extract(
                messages, ctx, session_time=session_time,
                session_summary=session_summary,
                tool_stats_text=tool_stats_text,
                archive_id=archive_id,
                **execution_options,
            )

        def reextract_profile(candidate):
            refreshed = [entry for entry in self._pipeline.filter_by_confidence(extract(), confidence_threshold)
                         if entry.category == "profile" and entry.owner_scope == candidate.owner_scope
                         and entry.target_uri in ("", candidate.target_uri)]
            if len(refreshed) != 1:
                raise ExtractionIncompleteError("profile refresh requires one complete source candidate")
            return refreshed[0]

        refresh_profile = None if self._fast_extraction else reextract_profile

        def preflight(candidates):
            resolver = self._writer._identity_resolver
            if resolver is not None:
                prepared = [candidate for candidate in candidates
                            if self._writer.prewrite_skip(candidate, ctx) is None]
                try:
                    resolver.preflight_new_batch(prepared, ctx)
                except ExtractionIncompleteError as exc:
                    candidate_checkpoint.invalidate_unaccepted_preparation()
                    raise MemoryCardFormatError(str(exc)) from exc

        publish = publication_scope or nullcontext

        def topic_scope():
            return topic_directory_scope(self, ctx) if publication_scope is not None else nullcontext()

        check_deadline()
        partial_candidates, partial_plans = [], []
        partial_extracted = partial_filtered = 0
        others_complete = False
        partial_error = None
        fast_failures = []
        fast_deferred = []
        partial_checkpoints = candidate_checkpoint.partial_checkpoints() if candidate_checkpoint is not None else []
        for partial in partial_checkpoints:
            stored, extracted, filtered_count = partial.load()
            if before_write is not None:
                before_write()
            completed = self._write_checkpointed_candidates(stored, ctx, partial, refresh_profile=refresh_profile,
                                                             publication_scope=publication_scope)
            if len(completed) != len(stored):
                raise ExtractionIncompleteError("accepted partial writes require recovery")
            partial_plans.extend(completed)
            partial_candidates.extend(partial.load()[0])
            partial_extracted += extracted
            partial_filtered += filtered_count
            others_complete |= partial.record["others_complete"]
        accepted = candidate_checkpoint.load() if candidate_checkpoint is not None else None
        completed_plans = []
        if _fast_pending:
            accepted = ([CandidateMemory(**c) for c in _fast_pending["candidates"]],
                        _fast_pending["extracted"], _fast_pending["filtered"])
            completed_plans = [WritePlan(**p) for p in _fast_pending["plans"]]
            fast_failures = _fast_pending["failures"]
            fast_deferred = _fast_pending["deferred"]
        if accepted is None:
            # Extraction must finish before the first accepted candidate is written.
            from extraction.tools import ExtractionRuntime
            runtime = ExtractionRuntime(candidate_checkpoint)
            candidates = (candidate_checkpoint.load_drafts() if self._node_processing_enabled
                          and candidate_checkpoint is not None
                          and (others_complete or not candidate_checkpoint.has_stage("native_extraction")) else None)
            if candidates is None:
                if self._node_processing_enabled:
                    with runtime.activate():
                        candidates = extract()
                    candidates = sorted(candidates, key=lambda c: c.category not in {"entity", "preference"})
                    candidates = [replace(c, node_draft_indices=[i]) if c.category in {"entity", "preference"}
                                  else c for i, c in enumerate(candidates)]
                elif self._fast_extraction:
                    from extraction.fast import FastPartialError

                    try:
                        candidates = extract()
                    except ExtractionBudgetError:
                        if candidate_checkpoint is not None or fast_source_part is not None:
                            raise
                        effective_time = session_time or datetime.now()
                        bounds = self._fast_extractor.source_ranges(
                            messages, effective_time, session_summary, tool_stats_text,
                            required=self._fast_extractor.profile_context(ctx))
                        if not bounds:
                            raise
                        receipt = FastCommitReceipt(self._fs, ctx)
                        receipt.bounds = bounds
                        receipt.signature = signature(session_time)
                        receipt.session_time = effective_time.isoformat()
                        receipt.result = _commit_result(archive_id, 0, 0, 0, [])
                        with receipt.lock():
                            receipt.start()
                            return commit_parts(receipt, effective_time)
                    except FastPartialError as exc:
                        candidates = self._pipeline._validate_candidates(
                            exc.candidates, ctx, allow_session_summary=True)
                        fast_failures = list(exc.failures)
                        fast_deferred = list(exc.deferred)
                    else:
                        fast_deferred = list(fast_diagnostics.get("deferred_items", []))
                else:
                    candidates = extract()
                if self._node_processing_enabled and candidate_checkpoint is not None and not runtime.entries:
                    candidate_checkpoint.save_drafts(candidates, messages)
            check_deadline()
            filtered = self._pipeline.filter_by_confidence(candidates, confidence_threshold)
            extracted_count, filtered_count = len(candidates), len(candidates) - len(filtered)
            if not self._fast_extraction and (self._defer_semantic or not self._node_processing_enabled):
                from commit.topic_aliases import reconcile_topic_aliases

                filtered = reconcile_topic_aliases(
                    filtered, messages, ctx, self._writer._identity_resolver, self._llm)
            if self._node_processing_enabled:
                def reconcile():
                    nonlocal extracted_count, filtered_count
                    if others_complete:
                        return []
                    others = runtime.reconcile(messages, ctx, archive_id)
                    drafts = [c for c in candidates if c.category in {"entity", "preference"}]
                    complete = self._pipeline._validate_candidates([*drafts, *others], ctx)
                    selected = self._pipeline.filter_by_confidence(complete, confidence_threshold)
                    extracted_count, filtered_count = len(complete), len(complete) - len(selected)
                    if candidate_checkpoint is not None:
                        candidate_checkpoint.save_drafts(complete, messages)
                    return [c for c in selected if c.category not in {"entity", "preference"}]

                completed_drafts = {index for candidate in partial_candidates
                                    for index in candidate.node_draft_indices}
                filtered = [candidate for candidate in filtered
                            if not completed_drafts.intersection(candidate.node_draft_indices)
                            and (not others_complete or candidate.category in {"entity", "preference"})]
                try:
                    filtered = self._node_processor().process(
                        filtered, messages, ctx, checkpoint=candidate_checkpoint,
                        reconcile=reconcile if runtime.entries else None,
                        protected_targets=[plan.target_uri for plan in partial_plans if plan.target_uri])
                except NodeProcessingPartialError as exc:
                    if candidate_checkpoint is None:
                        if not exc.candidates:
                            raise
                        filtered, partial_error = exc.candidates, exc
                    else:
                        prepared = sorted(self._deferred_candidates(exc.candidates),
                                          key=lambda candidate: not bool(candidate.target_uri))
                        if publication_scope is None:
                            preflight(prepared)
                        if before_write is not None:
                            before_write()
                        with publish(), topic_scope():
                            if publication_scope is not None:
                                preflight(prepared)
                            partial = candidate_checkpoint.accept_partial(
                                prepared, extracted_count, filtered_count, exc.failures,
                                others_complete=exc.others_complete or others_complete)
                        self._write_checkpointed_candidates(partial.load()[0], ctx, partial,
                                                            refresh_profile=refresh_profile,
                                                            publication_scope=publication_scope)
                        raise
            # Read-bound snapshots must consume their observed versions before
            # unbound source facts can merge into those nodes. Freeze this order
            # with the new checkpoint; accepted batches retain their exact order.
            filtered = sorted(self._deferred_candidates(filtered),
                              key=lambda candidate: not bool(candidate.target_uri))
            if self._card_format_enabled:
                from extraction.card_format import validate_memory_card
                for candidate in filtered:
                    validate_memory_card(candidate)
            if self._node_processing_enabled or self._fast_extraction:
                targets = [c.target_uri for c in filtered if c.target_uri]
                if len(targets) != len(set(targets)):
                    raise ExtractionIncompleteError("memory decisions require one update per target")
                if publication_scope is None:
                    if self._fast_extraction:
                        if candidate_checkpoint is None:
                            filtered = self._reconcile_fast_targets(filtered, ctx, fast_failures)
                    else:
                        for candidate in filtered:
                            if candidate.target_uri:
                                current = self._fs.read_node(candidate.target_uri, ctx)
                                version = current.metadata.get("version", 0)
                                if version != candidate.expected_version:
                                    raise ConcurrentModificationError(
                                        candidate.target_uri, candidate.expected_version, version)
            if before_write is not None:
                before_write()
            if candidate_checkpoint is not None:
                with publish(), topic_scope():
                    if self._fast_extraction:
                        filtered = self._reconcile_fast_targets(filtered, ctx, fast_failures)
                    preflight(filtered)
                    check_deadline()
                    if partial_checkpoints:
                        extracted_count = filtered_count = 0
                    checkpoint_options = {}
                    if fast_failures:
                        checkpoint_options["node_failures"] = fast_failures
                    if fast_deferred:
                        checkpoint_options["deferred_items"] = fast_deferred
                    filtered = candidate_checkpoint.accept(filtered, extracted_count, filtered_count,
                                                           **checkpoint_options)
        else:
            filtered, extracted_count, filtered_count = accepted
            if candidate_checkpoint is not None and self._fast_extraction:
                fast_failures = list(candidate_checkpoint.record.get("node_failures", []))
                fast_deferred = list(candidate_checkpoint.record.get("deferred_items", []))
            if candidate_checkpoint is not None and self._graph_enabled:
                candidate_checkpoint.restore_relation_tracking()
            if before_write is not None:
                before_write()

        # Step 3: Deduplicate (disabled — dedup causes -12% accuracy, see commit 85e0ef3)
        deduplicated = filtered

        # Proposals are transient ingestion inputs, never persisted as node metadata.
        from extraction.relation_proposals import take
        extraction_proposals = _fast_pending["proposals"] if _fast_pending else take(deduplicated)
        # Step 4: Write candidates (ContextWriter handles outbox registration internally)
        graph_batch = nullcontext()
        if self._graph_enabled and publication_scope is None:
            from fs.sql_adapter.session_mutation import active_session_guard
            from providers.relation_store.projection_batch import graph_projection_batch

            graph_batch = graph_projection_batch(active_session_guard())
        with graph_batch:
            if candidate_checkpoint is not None:
                plans = self._write_checkpointed_candidates(
                    deduplicated, ctx, candidate_checkpoint, refresh_profile=refresh_profile,
                    publication_scope=publication_scope)
            elif self._fast_extraction:
                with publish(), topic_scope():
                    if _on_fast_write_start is not None:
                        _on_fast_write_start()
                    try:
                        plans = self._write_fast_uncheckpointed_candidates(
                            deduplicated, ctx, completed_plans if _on_fast_write_start else None)
                    except FastPartRejected as exc:
                        exc.pending = {"candidates": [asdict(c) for c in deduplicated],
                                       "plans": [{"action": p.action, "target_uri": p.target_uri,
                                                  "merged_fields": p.merged_fields} for p in exc.completed_plans],
                                       "extracted": extracted_count, "filtered": filtered_count,
                                       "failures": fast_failures, "deferred": fast_deferred,
                                       "proposals": extraction_proposals}
                        raise
            else:
                with publish(), topic_scope():
                    plans = self._session_writer.write_candidates(deduplicated, ctx)

        deduplicated = [*partial_candidates, *deduplicated]
        plans = [*partial_plans, *plans]
        extracted_count += partial_extracted
        filtered_count += partial_filtered
        extraction_proposals.extend(take(partial_candidates))

        graph_diagnostics = None
        if self._graph_enabled and self._fast_extraction:
            with publish():
                graph_diagnostics = self.finish_partial_relations(
                    deduplicated, plans, ctx, checkpoint=candidate_checkpoint, proposals=extraction_proposals)
        elif self._graph_enabled and partial_error is None:
            from extraction.cross_prompt_relations import run_integrated_relations
            from extraction.relation_proposals import resolve_edges, union_edges
            native_edges, native_rejections = resolve_edges(
                extraction_proposals, deduplicated, plans, ctx, fs=self._fs,
                uri_resolver=self._uri_resolver)
            historical, diagnostics = [], None
            lookup_error = None
            if len(deduplicated) == len(plans) and self._relation_candidate_service is not None:
                try:
                    historical, diagnostics = self._relation_candidate_service.recommend(deduplicated, plans, ctx)
                except Exception as exc:
                    lookup_error = type(exc).__name__
            edges, graph_diagnostics = run_integrated_relations(
                messages,deduplicated,plans,ctx,fs=self._fs,vector_index=self._vector_index,
                embedder=self._embedder,llm=self._llm,historical_candidates=historical,
                historical_diagnostics=diagnostics)
            edges = union_edges(native_edges, edges)
            graph_diagnostics.update(node_extraction_relation_proposals=len(extraction_proposals),
                                     native_relation_accepted=len(native_edges),
                                     native_relation_rejections=native_rejections)
            if lookup_error:
                graph_diagnostics["historical_recommendation_failure"] = lookup_error
            with publish():
                graph_diagnostics.update(self._store_relations(edges, ctx, candidate_checkpoint))
        elif self._graph_enabled:
            with publish():
                graph_diagnostics = self.finish_partial_relations(
                    deduplicated, plans, ctx, proposals=extraction_proposals)

        result = _commit_result(archive_id, extracted_count, filtered_count, len(deduplicated), plans)

        if graph_diagnostics is not None:
            result["graph"] = graph_diagnostics
        if partial_error is not None:
            result.update(degraded=True, recovery_mode="partial",
                          failed_nodes=partial_error.failures,
                          reason=str(partial_error))
        for plan in plans:
            failure = plan.merged_fields.get("fast_failure")
            if isinstance(failure, dict) and failure not in fast_failures:
                fast_failures.append(failure)
        if fast_failures:
            result.update(degraded=True, fast_partial=result["writes_completed"] > 0, recovery_mode="partial",
                          failed_nodes=fast_failures, reason="fast extraction partial candidate degradation")
        if fast_deferred:
            result["deferred_items"] = fast_deferred

        return self._complete_commit_result(result, wait)

    def _reconcile_fast_targets(self, candidates, ctx, fast_failures):
        """Reconcile stale or out-of-scope Fast targets via 0-LLM replay or per-candidate isolation."""
        from core.errors import NodeNotFoundError

        resolver = self._writer._identity_resolver
        reconciled = []
        reconcile_failures = []
        first_conflict = None
        for candidate in candidates:
            if not candidate.target_uri:
                reconciled.append(candidate)
                continue
            try:
                current = self._fs.read_node(candidate.target_uri, ctx)
            except NodeNotFoundError:
                current = None
            version = current.metadata.get("version", 0) if current is not None else 0
            in_scope = current is not None
            if in_scope and resolver is not None:
                normalized = resolver._normalize_subject(candidate, ctx)
                try:
                    dir_matches = (
                        not resolver.handles(normalized)
                        or candidate.target_uri.rsplit("/", 1)[0] == resolver._directory(normalized, ctx)
                    )
                    in_scope = dir_matches and resolver._in_scope(current, normalized, ctx)
                except ValueError:
                    in_scope = False
            if current is not None and version == candidate.expected_version and in_scope:
                reconciled.append(candidate)
                continue
            revised = (
                self._replay_fast_candidate(candidate, current, ctx)
                if current is not None and in_scope
                else None
            )
            if revised is not None:
                reconciled.append(revised)
                continue
            conflict = ConcurrentModificationError(
                candidate.target_uri, candidate.expected_version, version,
            )
            if len(candidates) > 1:
                if first_conflict is None:
                    first_conflict = conflict
                reason = "Concurrent modification" if in_scope else "Target identity or scope changed"
                error = f"{reason} on {candidate.target_uri}: expected v{candidate.expected_version}, found v{version}"
                reconcile_failures.append(self._fast_failure(candidate, error))
                continue
            raise conflict
        if not reconciled and first_conflict is not None:
            raise first_conflict
        fast_failures.extend(reconcile_failures)
        return reconciled

    @staticmethod
    def _is_fast_target_conflict(candidate, exc) -> bool:
        if not candidate.target_uri or exc is None:
            return False
        if isinstance(exc, ConcurrentModificationError):
            return True
        if isinstance(exc, ValueError):
            msg = str(exc)
            return (
                "memory changed since extraction" in msg
                or "update target must exist in the candidate scope" in msg
            )
        return False

    def _try_replay_stale_fast_target(self, candidate, ctx):
        from core.errors import NodeNotFoundError

        try:
            current = self._fs.read_node(candidate.target_uri, ctx)
        except NodeNotFoundError:
            return None
        if current.metadata.get("version") == candidate.expected_version:
            return None
        return self._replay_fast_candidate(candidate, current, ctx)

    def _replay_fast_candidate(self, candidate, current, ctx):
        from extraction.incremental_edit import replay_fast_incremental_candidate

        return replay_fast_incremental_candidate(
            candidate, current, self._schema_registry, ctx,
            card_format_enabled=self._card_format_enabled,
            activation_enabled=self._graph_enabled,
        )

    @staticmethod
    def _fast_failure(candidate, error: object) -> dict:
        from extraction.incremental_edit import INCREMENTAL_REPLAY_KEY, INCREMENTAL_TOOLS

        steps = candidate.metadata.get(INCREMENTAL_REPLAY_KEY)
        tool = "edit_memory"
        if isinstance(steps, list):
            for step in reversed(steps):
                if isinstance(step, dict) and step.get("tool") in INCREMENTAL_TOOLS:
                    tool = step["tool"]
                    break
        return {"tool": tool, "target_uri": candidate.target_uri, "error": str(error)[:300]}

    @classmethod
    def _fast_degraded_plan(cls, candidate, error: object) -> WritePlan:
        return WritePlan(
            action="skip",
            target_uri=candidate.target_uri,
            merged_fields={"status": "fast_partial_degraded", "fast_failure": cls._fast_failure(candidate, error)},
        )

    def _write_fast_uncheckpointed_candidates(self, candidates, ctx, completed_plans=None):
        from core.errors import OperationDeadlineExceededError

        plans = list(completed_plans or ())
        for candidate in candidates[len(plans):]:
            for attempt in range(3):
                try:
                    plans.append(self._session_writer.write_candidate(candidate, ctx))
                    break
                except (ConcurrentModificationError, ValueError) as exc:
                    if not self._is_fast_target_conflict(candidate, exc):
                        if completed_plans is not None:
                            raise
                        logger.error(
                            "Failed to write candidate %s/%s: %s",
                            candidate.category, candidate.routing_key, exc,
                            exc_info=True,
                        )
                        break
                    if attempt < 2:
                        revised = self._try_replay_stale_fast_target(candidate, ctx)
                        if revised is not None:
                            candidate = revised
                            logger.info(
                                "Replayed Fast incremental update on refreshed target: %s v%s",
                                candidate.target_uri, candidate.expected_version,
                            )
                            continue
                    plans.append(self._fast_degraded_plan(candidate, exc))
                    break
                except Exception as exc:
                    if completed_plans is not None:
                        if isinstance(exc, (WriteNotStartedError, WriteRejectedBeforePersistenceError)):
                            raise FastPartRejected(str(exc), plans) from exc
                        raise
                    if isinstance(exc, OperationDeadlineExceededError):
                        raise
                    logger.error(
                        "Failed to write candidate %s/%s: %s",
                        candidate.category, candidate.routing_key, exc,
                        exc_info=True,
                    )
                    break
        return plans

    def _complete_commit_result(self, result, wait):
        # Both engines preserve the existing completed-task contract.
        if not wait:
            task_id = str(uuid.uuid4())
            with self._tasks_lock:
                self._tasks[task_id] = {"status": "completed", "result": result}
            result["task_id"] = task_id
            result["status"] = "completed"

        return result

    def _store_relations(self, edges, ctx, checkpoint=None):
        tracking = bool(edges) and checkpoint is not None and checkpoint.begin_relation_write()
        try:
            self._relation_store.upsert_edges(edges, ctx)
        except Exception as exc:
            logger.exception("Graph relation persistence failed")
            return {"status": "persistence_failed", "relation_persisted": 0,
                    "persistence_error": type(exc).__name__}
        if tracking:
            checkpoint.complete_relation_write()
        return {"relation_persisted": len(edges)}

    def finish_partial_relations(self, candidates, plans, ctx, *, checkpoint=None, proposals=None):
        if not self._graph_enabled:
            return {}
        from extraction.relation_proposals import resolve_edges, take
        proposals = take(candidates) if proposals is None else proposals
        edges, rejected = resolve_edges(proposals, candidates, plans, ctx, fs=self._fs)
        return {"native_relation_accepted": len(edges), "native_relation_rejections": rejected,
                **self._store_relations(edges, ctx, checkpoint)}

    def _can_defer(self, candidate):
        return (
            self._defer_semantic and not candidate.target_uri and bool(candidate.provenance_ids)
            and candidate.category in {"entity", "preference", "pattern", "event", "case"}
            and self._writer._identity_resolver.handles(candidate)
        )

    def _deferred_candidates(self, candidates):
        return [
            replace(candidate, metadata={**candidate.metadata, "dreaming_deferred": True})
            if self._can_defer(candidate) else candidate
            for candidate in candidates
        ]

    def _node_processor(self):
        from extraction.prefetch import MemoryPrefetcher
        resolver = self._writer._identity_resolver
        prefetcher = (MemoryPrefetcher(self._fs, self._vector_index, self._embedder,
                                     self._schema_registry, resolver.uris)
                      if self._vector_index is not None and self._embedder is not None else None)
        return NodeProcessor(resolver, self._llm, prefetcher,
                             defer_existing=self._can_defer if self._defer_semantic else None)

    def _write_checkpointed_candidates(self, candidates, ctx, checkpoint, *, refresh_profile=None,
                                       source_only=False, publication_scope=None):
        """Reuse durable drafts and receipts; never guess whether a write committed."""
        from service.extraction_checkpoint import RecoveryNeedsConfirmationError
        publish = publication_scope or nullcontext
        plans = []
        for index, candidate in enumerate(candidates):
            check_deadline()
            completed = checkpoint.completed(index)
            if completed is not None:
                plans.append(WritePlan(**completed))
                continue
            # The frozen inputs prove these candidates cannot reach storage,
            # including old checkpoints that marked them 'writing' before skip.
            skipped = self._writer.prewrite_skip(candidate, ctx)
            if skipped is not None:
                with publish():
                    checkpoint.complete(index, skipped)
                plans.append(skipped)
                continue
            if checkpoint.outcome_uncertain(index):
                with publish():
                    resolver = self._writer._identity_resolver
                    normalized = resolver._normalize_subject(candidate, ctx)
                    committed = receipt_plan(self._fs, resolver.uris, normalized, ctx,
                                             outbox_store=self._outbox_store)
                    if committed is None:
                        raise RecoveryNeedsConfirmationError(
                            f"write outcome needs confirmation for operation {candidate.write_operation_id}")
                    checkpoint.complete(index, committed)
                plans.append(committed)
                continue
            if source_only:
                plan = WritePlan(action="skip", target_uri=candidate.target_uri,
                                 merged_fields={"status": "source_preserved"})
                with publish():
                    checkpoint.complete(index, plan)
                plans.append(plan)
                continue
            for attempt in range(3):
                check_deadline()
                try:
                    plan = self._persist_checkpointed_candidate(candidate, ctx, checkpoint, index, publication_scope)
                except WriteNotStartedError as exc:
                    from core.errors import LLMTransientError, MemoryCardFormatError
                    from fs.sql_adapter.session_mutation import SessionMutationBusyError
                    if (publication_scope is not None and not candidate.target_uri and attempt < 2
                            and isinstance(exc.__cause__, ConcurrentModificationError)):
                        continue
                    if (self._fast_extraction
                            and self._is_fast_target_conflict(candidate, exc.__cause__)):
                        if attempt < 2:
                            revised = self._try_replay_stale_fast_target(candidate, ctx)
                            if revised is not None:
                                with publish():
                                    candidate = checkpoint.revise_unwritten(index, revised)
                                logger.info("Replayed Fast incremental update on refreshed target: %s v%s",
                                            candidate.target_uri, candidate.expected_version)
                                continue
                        if len(candidates) > 1 and (
                            any(plan.action != "skip" for plan in plans) or index < len(candidates) - 1
                        ):
                            degraded_plan = self._fast_degraded_plan(candidate, exc.__cause__)
                            with publish():
                                checkpoint.complete(index, degraded_plan)
                            plans.append(degraded_plan)
                            break
                    if (refresh_profile is not None
                            and candidate.category == "profile" and candidate.target_uri
                            and isinstance(exc.__cause__, ConcurrentModificationError)):
                        if attempt == 2:
                            raise ExtractionIncompleteError("profile update remains concurrently modified") from exc
                        check_deadline()
                        refreshed = refresh_profile(candidate)
                        with publish():
                            candidate = checkpoint.revise_unwritten(index, refreshed)
                        logger.info("Refreshed concurrently updated profile: %s", candidate.target_uri)
                        continue
                    if (self._node_processing_enabled and not candidate.metadata.get("deterministic")
                            and candidate.category in {"entity", "preference"}
                            and isinstance(exc.__cause__, ConcurrentModificationError)):
                        revised = self._node_processor().process(
                            checkpoint.reprocessing_drafts(candidate),
                            checkpoint.draft_source(), ctx, target_candidate=candidate)
                        if (len(revised) != 1 or candidate.target_uri
                                and revised[0].target_uri != candidate.target_uri):
                            raise MemoryCardFormatError(
                                "node revision must preserve one accepted target: " + candidate.target_uri)
                        with publish():
                            candidate = checkpoint.revise_unwritten(index, revised[0])
                        try:
                            plan = self._persist_checkpointed_candidate(candidate, ctx, checkpoint, index, publication_scope)
                        except WriteNotStartedError as retry_error:
                            if isinstance(retry_error.__cause__,
                                          (MemoryCardFormatError, LLMTransientError, SessionMutationBusyError)):
                                raise retry_error.__cause__
                            raise
                        plans.append(plan)
                        break
                    if isinstance(exc.__cause__,
                                  (MemoryCardFormatError, LLMTransientError, SessionMutationBusyError)):
                        raise exc.__cause__
                    logger.error("Accepted candidate rejected before writing: %s", exc)
                    break
                plans.append(plan)
                break
        return plans

    def _persist_checkpointed_candidate(self, candidate, ctx, checkpoint, index, publication_scope):
        fast_write = self._fast_writer is not None and checkpoint.journal.fast_extraction
        writer = self._session_writer if fast_write else self._writer
        if publication_scope is None:
            checkpoint.begin(index)
            try:
                plan = writer.write_candidate(candidate, ctx)
            except (WriteNotStartedError, WriteRejectedBeforePersistenceError) as exc:
                checkpoint.reject(index, str(exc))
                raise
            checkpoint.complete(index, plan)
            return plan

        builder = writer._archive_builder
        prepared = None

        def input_key(incoming, plan):
            fields = {k: v for k, v in plan.merged_fields.items() if k != "updated_at"}
            return incoming, plan.action, plan.target_uri, fields, plan.relation_edges

        def build_archive(incoming, plan, write_ctx):
            if fast_write or not builder.needs_model(incoming, plan):
                return builder.build(incoming, plan, write_ctx)
            if prepared is None or prepared[0] != input_key(incoming, plan):
                raise ArchivePreparationRequired(incoming, plan)
            return prepared[1]

        for attempt in range(3):
            with publication_scope():
                try:
                    plan = writer.write_candidate(
                        candidate, ctx, build_archive=build_archive,
                        before_persistence=lambda: checkpoint.begin(index))
                except ArchivePreparationRequired as required:
                    pending = required
                except (WriteNotStartedError, WriteRejectedBeforePersistenceError) as exc:
                    checkpoint.reject(index, str(exc))
                    raise
                else:
                    checkpoint.complete(index, plan)
                    return plan
            if attempt == 2:
                with publication_scope():
                    checkpoint.reject(index, "memory changed during merge preparation")
                raise ExtractionIncompleteError("memory changed during merge preparation")
            try:
                key = deepcopy(input_key(pending.candidate, pending.plan))
                prepared = (key, builder.build(pending.candidate, pending.plan, ctx))
            except Exception as exc:
                with publication_scope():
                    checkpoint.reject(index, str(exc))
                error_type = WriteDeadlineExceededError if isinstance(exc, OperationDeadlineExceededError) else WriteNotStartedError
                raise error_type(str(exc)) from exc

    def write_raw_chunk(
        self,
        messages: list[dict],
        ctx: RequestContext,
        chunk_index: int = 0,
        session_id: str = "",
        session_time=None,
        candidate_checkpoint=None,
    ) -> dict:
        """Write raw chunk text as a session_archive node for retrieval.

        Stores the original conversation text so that details missed by
        structured extraction can still be found via vector search.

        Args:
            messages: List of message dicts in this chunk
            ctx: RequestContext for this operation
            chunk_index: Index of this chunk within the session
            session_id: Session identifier for unique routing key
            session_time: Optional datetime for temporal context

        Returns:
            Dict with write result
        """
        check_deadline()
        accepted = candidate_checkpoint.load() if candidate_checkpoint is not None else None
        if accepted is not None:
            plans = self._write_checkpointed_candidates(accepted[0], ctx, candidate_checkpoint)
            if not plans:
                raise RuntimeError("raw chunk rejected before writing")
            return {"action": plans[0].action, "target_uri": plans[0].target_uri}
        if not messages:
            return {"action": "skip", "reason": "empty messages"}

        # Format messages into plain text
        lines = []
        participants = set()
        for msg in messages:
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            if isinstance(content, list):
                content = " ".join(
                    b.get("text", "") for b in content
                    if isinstance(b, dict) and b.get("text")
                )
            if content:
                lines.append(f"{role}: {content}")
                if role not in ("system", "assistant"):
                    participants.add(role)

        raw_text = "\n".join(lines)
        if not raw_text.strip():
            return {"action": "skip", "reason": "no text content"}

        # Build unique routing key
        sid = session_id[:8] if session_id else "unknown"
        time_str = ""
        if session_time:
            try:
                from datetime import datetime
                if isinstance(session_time, datetime):
                    time_str = session_time.strftime("%Y%m%d")
                elif isinstance(session_time, str):
                    time_str = session_time[:10].replace("-", "")
            except Exception:
                pass
        routing_key = f"chunk_{time_str}_{sid}_{chunk_index}"

        # Build abstract from first ~200 chars
        abstract = raw_text[:200].replace("\n", " ")
        if len(raw_text) > 200:
            abstract += "..."

        # Build overview from first few messages
        overview_lines = lines[:5]
        overview = "\n".join(overview_lines)
        if len(lines) > 5:
            overview += f"\n... ({len(lines) - 5} more messages)"

        candidate = CandidateMemory(
            category="session_archive",
            owner_scope="user",
            routing_key=routing_key,
            abstract=abstract,
            overview=overview,
            content=raw_text,
            confidence=1.0,
            when=str(session_time) if session_time else None,
            who=", ".join(participants) if participants else None,
        )

        if candidate_checkpoint is not None:
            check_deadline()
            accepted = candidate_checkpoint.accept([candidate], 1, 0)
            plans = self._write_checkpointed_candidates(accepted, ctx, candidate_checkpoint)
            if not plans:
                raise RuntimeError("raw chunk rejected before writing")
            plan = plans[0]
        else:
            plan = self._session_writer.write_candidate(candidate, ctx)
        return {
            "action": plan.action,
            "target_uri": plan.target_uri,
        }

    def commit_session_async(
        self,
        messages: list[dict],
        ctx: RequestContext,
        confidence_threshold: float = 0.5,
        session_time=None,
        session_summary: str = "",
        tool_stats_text: str = "",
        *, resume_id: str | None = None,
    ) -> str:
        """Fire-and-forget version of commit_session.

        Dispatches extraction + write to a background thread and returns
        a task_id immediately.  The caller can poll get_task_status(task_id)
        for the result.

        Returns:
            task_id string for tracking the background job.
        """
        thread_bound = getattr(type(self._fs), "requires_thread_bound_access", None)
        if callable(thread_bound) and thread_bound(self._fs):
            raise RuntimeError("an owning SQL session requires a separate service background handoff")
        task_id = str(uuid.uuid4())
        with self._tasks_lock:
            self._tasks[task_id] = {"status": "processing", "result": None}

        def _run():
            try:
                result = self.commit_session(
                    messages=messages,
                    ctx=ctx,
                    confidence_threshold=confidence_threshold,
                    wait=True,
                    session_time=session_time,
                    session_summary=session_summary,
                    tool_stats_text=tool_stats_text,
                    **({"resume_id": resume_id} if resume_id else {}),
                )
                with self._tasks_lock:
                    self._tasks[task_id] = {"status": "completed", "result": result}
            except Exception as exc:
                logger.error("commit_session_async failed for task %s: %s", task_id, exc, exc_info=True)
                with self._tasks_lock:
                    self._tasks[task_id] = {"status": "failed", "error": str(exc)}
                    if isinstance(exc, FastCommitInterrupted):
                        self._tasks[task_id]["progress"] = exc.progress

        t = threading.Thread(target=_run, daemon=True, name=f"commit-{task_id[:8]}")
        t.start()
        return task_id

    def list_fast_commit_ids(self, ctx: RequestContext) -> list[str]:
        """Discover unfinished direct Fast submissions for this session after a restart."""
        parent = f"ctx://{ctx.account_id}/sessions/{ctx.session_id}/stage_results"
        after = None
        ids = []
        while page := self._fs.list_node_summaries_page(parent, ctx, limit=100, after_uri=after):
            ids.extend(n.metadata["fast_resume_id"] for n in page
                       if n.metadata.get("fast_resume_id") and n.metadata.get("fast_status") != "completed"
                       and n.metadata.get("owner_user_id") == ctx.user_id
                       and n.metadata.get("owner_agent_id") == ctx.agent_id)
            after = page[-1].uri
        return ids

    def get_fast_commit_status(self, resume_id: str, ctx: RequestContext) -> dict:
        """Read durable progress for an interrupted direct Fast commit."""
        receipt = FastCommitReceipt(self._fs, ctx, resume_id)
        receipt.load()
        return receipt.status()

    def get_task_status(self, task_id: str) -> dict | None:
        """Check status of an async commit_session task."""
        with self._tasks_lock:
            return self._tasks.get(task_id)

    def write_memory(
        self,
        candidate: CandidateMemory,
        ctx: RequestContext,
    ) -> dict:
        """Write a single candidate memory.

        Bypasses extraction - use when you already have a CandidateMemory.

        Args:
            candidate: CandidateMemory to write
            ctx: RequestContext for this operation

        Returns:
            Dict with write result:
            {
                "action": str,
                "target_uri": str,
                "merged_fields": dict,
            }
        """
        plan = self._writer.write_candidate(candidate, ctx)

        return {
            "action": plan.action,
            "target_uri": plan.target_uri,
            "merged_fields": plan.merged_fields,
        }

    def write_memories(
        self,
        candidates: list[CandidateMemory],
        ctx: RequestContext,
        parallel: bool = True,
    ) -> list[dict]:
        """Write multiple candidate memories.

        Args:
            candidates: List of CandidateMemory to write
            ctx: RequestContext for these operations
            parallel: If True, write in parallel (default True)

        Returns:
            List of write result dicts
        """
        # Deduplicate (disabled — dedup causes -12% accuracy, see commit 85e0ef3)
        deduplicated = candidates

        # Write (ContextWriter handles outbox registration internally)
        if parallel:
            plans = self._writer.write_candidates_parallel(deduplicated, ctx)
        else:
            plans = self._writer.write_candidates(deduplicated, ctx)

        return [
            {
                "action": p.action,
                "target_uri": p.target_uri,
                "merged_fields": p.merged_fields,
            }
            for p in plans
        ]


# Singleton instances for simple usage
# In production, use dependency injection
_default_write_api: Optional[MemoryWriteAPI] = None


def init_write_api(
    fs: ContextFS,
    llm: LLM,
    outbox_store: Optional[OutboxStore] = None,
    schema_registry=None,
    vector_index=None,
    embedder=None,
    uri_resolver=None,
    internal_tool_usage_tracker=None,
    source_occurrence_reconciliation_enabled: bool = False,
    dual_pass_enabled: bool = False,
    node_processing_enabled: bool = False,
) -> MemoryWriteAPI:
    """Initialize the global write API instance.

    Args:
        fs: ContextFS implementation
        llm: LLM instance for extraction
        outbox_store: Optional OutboxStore for async indexing
        schema_registry: Optional SchemaRegistry for dynamic tool generation
        vector_index: Optional VectorIndex for prefetching existing memories
        embedder: Optional Embedder for prefetching existing memories
        uri_resolver: Optional URIResolver for prefetching existing memories
        internal_tool_usage_tracker: Optional tracker for oGMem internal tool calls

    Returns:
        Configured MemoryWriteAPI instance
    """
    global _default_write_api
    _default_write_api = MemoryWriteAPI(
        fs, llm, outbox_store, schema_registry,
        vector_index, embedder, uri_resolver,
        internal_tool_usage_tracker,
        source_occurrence_reconciliation_enabled=source_occurrence_reconciliation_enabled,
        dual_pass_enabled=dual_pass_enabled,
        node_processing_enabled=node_processing_enabled,
    )
    return _default_write_api


def get_write_api() -> Optional[MemoryWriteAPI]:
    """Get the global write API instance.

    Returns:
        MemoryWriteAPI if initialized, None otherwise
    """
    return _default_write_api


# ---------------------------------------------------------------------------
# Read / Search API
# ---------------------------------------------------------------------------

from core.errors import AccessDeniedError
from core.errors import ValidationError as CoreValidationError
from core.models import (
    RetrievalConfig,
    RetrievedBlock,
    RetrieverMode,
    SearchMemoryResult,
)
from core.validation import validate_search_candidate_limit
from retrieval.context_reader import ContextReader
from retrieval.pipeline import RetrievalPipeline


class MessageEvidenceProvider(Protocol):
    def __call__(self, query: str, ctx: RequestContext, *, top_k: int) -> MessageEvidenceResult | None: ...


class ReadAPI:
    """Public API for memory search and read operations.

    Exposes two tools consumed by AI agents:
      - search_memory: semantic retrieval -> structured SearchMemoryResult
      - read_memory: URI-based read -> RetrievedBlock with full content
    """

    def __init__(
        self,
        pipeline: RetrievalPipeline,
        read_service: ContextReader | None = None,
        config: RetrievalConfig | None = None,
        *,
        message_evidence_provider: MessageEvidenceProvider | None = None,
    ) -> None:
        self._pipeline = pipeline
        self._read_service = read_service
        self._cfg = config or RetrievalConfig()
        self._message_evidence_provider = message_evidence_provider

    def prepare_query_vector(self, query: str, *, fatal_errors: tuple[type[BaseException], ...] = ()) -> list[float]:
        """Prepare one semantic vector for related searches in a request."""
        from retrieval.query_planner import sanitize_query

        text = sanitize_query(query or "")
        if not text:
            raise CoreValidationError("query", "query must not be empty")
        return self._pipeline.seed_retriever.embed_query(text, fatal_errors=fatal_errors)

    def append_graph_supplement(self, items, query, stats, ctx, budget, formatter, *, observe=False):
        supplement = getattr(self._pipeline,"_graph_supplement",None)
        if not (self._cfg.enable_graph_expansion and self._cfg.graph_supplement_enabled and supplement):
            return items
        try:
            return supplement.deliver(items, query, stats, ctx, budget, formatter, observe=observe)
        except (OperationDeadlineExceededError, UsagePersistenceError):
            raise
        except Exception as exc:
            logger.warning("Graph delivery failed; preserving baseline: %s",exc)
            failures = stats.get("graph_supplement_delivery", {}).get("read_failures")
            fallback = dict(error=type(exc).__name__, added_uris=[], baseline_prefix_unchanged=True)
            if failures:
                fallback["read_failures"] = failures
            stats["graph_supplement_delivery"] = fallback
            return items

    def search_memory(
        self,
        query: str,
        ctx: RequestContext,
        *,
        top_k: int = 10,
        categories: list[str] | None = None,
        target_uri: str | None = None,
        session_archive: dict | None = None,
        score_threshold: float | None = None,
        include_debug: bool = False,
        mode: str = RetrieverMode.QUICK,
        fill_content_for_top_k: int = 0,
        context_type: str | None = None,
        resource_type: str | None = None,
        memory_directories: list[str] | None = None,
        collect_graph_supplement: bool = False,
        use_scene: bool | None = None,
        final_top_k: int | None = None,
        hints: dict | None = None,
        rank_by_score: bool = False,
        query_vector: list[float] | None = None,
        _include_message_evidence: bool | None = None,
    ) -> SearchMemoryResult:
        if not (query or "").strip():
            raise CoreValidationError("query", "query must not be empty")
        validate_search_candidate_limit(top_k, self._cfg.max_top_k)

        if target_uri:
            prefix = f"ctx://{ctx.account_id}/"
            if target_uri.startswith("ctx://") and not target_uri.startswith(prefix):
                raise AccessDeniedError(target_uri, ctx.account_id, "target_uri account mismatch")

        span_scope = collect_search_spans() if include_debug else nullcontext(None)
        with span_scope as spans:
            with search_phase("search_api"):
                result = self._pipeline.run(
                    query, ctx,
                    top_k=top_k,
                    categories=categories,
                    target_uri=target_uri,
                    session_archive=session_archive,
                    score_threshold=score_threshold,
                    mode=mode,
                    fill_content_for_top_k=fill_content_for_top_k,
                    context_type=context_type,
                    resource_type=resource_type,
                    memory_directories=memory_directories,
                    **({"collect_graph_supplement": True} if collect_graph_supplement else {}),
                    **({"use_scene": use_scene} if use_scene is not None else {}),
                    final_top_k=final_top_k,
                    hints=hints,
                    **({"rank_by_score": True} if rank_by_score else {}),
                    **({"query_vector": query_vector} if query_vector is not None else {}),
                )

                include_evidence = (_include_message_evidence if _include_message_evidence is not None
                                    else not categories and not memory_directories)
                if (self._message_evidence_provider is not None and include_evidence and result is not None
                        and not target_uri and not resource_type and context_type in (None, "MEMORY")):
                    try:
                        evidence = self._message_evidence_provider(query, ctx, top_k=final_top_k or top_k)
                        if evidence is not None:
                            result.message_evidence = evidence.to_dict()
                    except (AccessDeniedError, PermissionError):
                        result.message_evidence = None
                        if getattr(self._cfg, "feedback_observation_enabled", False) is True:
                            result._feedback_denied = getattr(result, "_feedback_denied", 0) + 1

            if include_debug and result is not None and hasattr(result.trace, "phase_metrics") and spans is not None:
                result.trace.phase_metrics = search_phase_metrics(spans)
            elif not include_debug and result is not None:
                result.trace = None

        return result

    def read_memory(
        self,
        uri: str,
        ctx: RequestContext,
        *,
        unit_key: str | None = None,
    ) -> RetrievedBlock:
        """Read L2 md file content by URI.

        Since search_memory already returns abstract in results,
        read_memory only reads the actual md file content.
        """
        return self._read_service.read(uri, ctx=ctx, unit_key=unit_key, propagate=FATAL_READ_ERRORS)

    def read_memories(
        self, requests: list[tuple[str, str | None]], ctx: RequestContext,
    ) -> dict[tuple[str, str | None], RetrievedBlock | Exception]:
        return self._read_service.read_many(requests, ctx, propagate=FATAL_READ_ERRORS)
