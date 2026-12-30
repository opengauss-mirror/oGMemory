# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""MemoryService — Core oG-Memory business logic, decoupled from transport.

Used by both:
  - server/app.py        (HTTP / Flask mode)
  - bridge/memory_api.py (CLI / subprocess mode)
"""

from __future__ import annotations

import importlib.metadata as _metadata
import json
import logging
import os
import re as _re
import threading
from collections import Counter
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import copy_context
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC
from datetime import datetime as _dt
from functools import partial, wraps
from time import monotonic, time_ns
from typing import Any
from uuid import uuid4

from billing.context import billing_scope, copy_billing_context
from billing.models import MeterKey, QuotaDecision, QuotaExceededError
from commit.outbox_scope import capture_outbox_events, current_outbox_events
from commit.write_receipts import WriteOutcomeUnknownError
from core.enums import NON_INDEX_FEEDBACK_EVENTS
from core.errors import (
    AccessDeniedError,
    ExtractionIncompleteError,
    LLMTransientError,
    MaintenanceError,
    MemoryCardFormatError,
    OperationDeadlineExceededError,
    ToolCallProtocolError,
    ValidationError,
    WriteCompletionUnconfirmedError,
)
from core.lexical import purge_lexical_account
from core.models import (
    ArchiveRef,
    CandidateMemory,
    ComposedContext,
    ContextNode,
    RequestContext,
    RetrievalConfig,
    Role,
    SeedHit,
    TokenBudget,
)
from core.operation_deadline import check_deadline, operation_deadline
from core.resource_identity import ResourceIdentityError, normalize_posix_relative_path
from core.write_contract import (
    CLIENT_REQUEST_ID_MAX_LENGTH,
    OUTCOMES_KEY,
    PUBLIC_FIELDS,
    error_fields,
    extract_client_request_id,
    needs_projection_refresh,
    normalize_write_result,
    projection_outcome,
    safe_client_request_id,
    store_outcome,
    write_request_contract,
)

# Chunking support
from extraction.chunking import ConversationChunker
from fs.trace_contract import iter_skill_trace_pages
from fs.sql_adapter.session_mutation import SessionMutationBusyError
from providers.config import ProviderConfig
from providers.llm import get_openai_llm
from providers.token_tracker import UsagePersistenceError, request_usage_scope
from providers.unified_config import OgMemConfig, get_config, validate_storage_backend
from retrieval.bm25_index import Bm25Index
from retrieval.code_intent_filter import classify_code_retrieval_intent
from retrieval.code_retrieval import (
    ActiveCodeSearchOutcome,
    ActiveCodeSearchRequest,
    CodeRetrievalService,
    CodeSearchBudget,
    CodeSearchScope,
    format_code_evidence_entries,
)
from retrieval.context_reader import ContextReader
from retrieval.evidence_selector import (
    FATAL_READ_ERRORS,
    canonical_uri,
    hydrate_evidence,
    select_evidence,
)
from retrieval.hierarchical_searcher import HierarchicalSearcher
from retrieval.identity import memory_identity, memory_unit_key
from retrieval.pipeline import RetrievalPipeline, submit_joined_read
from retrieval.query_planner import QueryPlanner, sanitize_query
from retrieval.result_ranker import ResultRanker
from retrieval.seed_retriever import SeedRetriever
from server.api_keys import APIKeyManager
from server.audit import AuditService
from server.auth import (
    AuthenticationError,
    AuthorizationError,
    AuthService,
    ControlPlaneDisabledError,
    ResolvedIdentity,
)
from server.control_plane_store import ControlPlaneStore
from server.internal_tool_usage import InternalToolUsageStore, InternalToolUsageTracker
from server.mcp_security import CODE_EVIDENCE_UNTRUSTED_NOTICE
from server.recall_observation import RecallObservation
from server.tenant_admin import TenantAdminService
from service.code_file_edit import CodeFileEditService
from service.code_resource_lifecycle import CodeResourceLifecycleService
from service.code_workspace_sync import (
    CodeWorkspaceRegistryResolver,
    CodeWorkspaceSyncService,
    ResolvedCodeWorkspace,
    WorkspaceResolutionError,
)
from service.extraction_checkpoint import (
    AGENT_TURN_PROJECTION_BARRIER,
    EXTENSION_KEY,
    ExtractionBatchJournal,
    RecoveryNeedsConfirmationError,
    RecoveryPersistenceError,
    frozen_extraction_config,
    recovery_owner,
    request_message_id,
)
from service.extraction_receipts import read as read_extraction_receipt
from service.extraction_receipts import request_belongs_to_batch
from service.extraction_recovery_discovery import (
    AGENT_TURN_PENDING,
    AGENT_TURN_READY_AT,
    has_schedulable_retry_status,
)
from service.extraction_retry import (
    MAX_ATTEMPTS,
    ExtractionRetryWorker,
    is_frozen_source_retry,
    retry_failed_source,
    source_only_reason,
    source_only_recovery,
)
from service.lifecycle_checkpoint import LifecycleBatchJournal, lifecycle_kind
from service.tool_output import ToolOutputFilterService, ToolOutputRepository
from session.models import ArchiveEntry, SessionMessage, SessionWindowState
from session.rolling_compressor import RollingCompressor
from session.session_manager import SessionManager, SessionOperationInProgress
from session.topic_buffer import SlotContent

try:
    from pyagfs import AGFSClient

    from commit.outbox_store import OutboxStore
    from fs.agfs_adapter import AGFSContextFS, AGFSTraceEventStore
    from fs.agfs_adapter.client import create_agfs_client
    from providers.relation_store.agfs_relation_store import AGFSRelationStore
    from service.api import MemoryWriteAPI, ReadAPI
    _HAS_AGFS = True
except ImportError:
    _HAS_AGFS = False

try:
    from commit.sql_outbox_store import SQLOutboxStore
    from fs.sql_adapter import SQLContextFS
    from providers.relation_store.sql_relation_store import SQLRelationStore
    _HAS_SQL = True
except ImportError:
    _HAS_SQL = False

logger = logging.getLogger("ogmem.service")
_COMPOSE_SEARCH_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="compose-search")


class _StorageUnavailable(RuntimeError):
    """The configured storage cannot be used by this service instance."""


def _ambiguous_pending_replay(pending, messages, client_request_id):
    if not pending or client_request_id:
        return False
    source = {(value["role"], value["content"]) for value in pending["snapshot"]}
    return any(
        isinstance(message, dict) and not message.get("id")
        and (message.get("role", "user"),
             extract_content_and_tool_calls(message.get("content", "")).get("text", "")) in source
        for message in messages
    )


def _after_turn_deadline(function):
    """An explicit budget belongs to a synchronous caller, never a background job."""
    @wraps(function)
    def bounded(self, params):
        params = params or {}
        if "timeoutSeconds" not in params:
            return function(self, params)
        timeout = params["timeoutSeconds"]
        if timeout is None:
            raise ValueError("timeoutSeconds must be a positive finite number")
        request_id = extract_client_request_id(params)
        if not request_id and not self._param_bool(params, "wait", "wait", default=False):
            raise ValueError("timeoutSeconds requires wait=true or clientRequestId")
        try:
            with operation_deadline(timeout):
                return function(self, params)
        except OperationDeadlineExceededError as exc:
            return {"ok": False, "status": "failed", "retryable": True, "error": str(exc),
                    **error_fields(exc, request_id)}
    return bounded


def _normalize_session_params(params: dict | None) -> dict:
    normalized = dict(params) if params else {}
    if not normalized.get("sessionId") and normalized.get("session_id"):
        return {**normalized, "sessionId": normalized["session_id"]}
    return normalized


@dataclass(frozen=True)
class _SessionGuardPolicy:
    skip_when: Callable[[Any, dict[str, Any]], bool] | None = None
    refresh: bool = True
    save_state: bool = True
    allow_identity_lock_wait_for_sync_requests: bool = False
    force_request_wait_when_guarded: bool = False


_DEFAULT_SESSION_GUARD_POLICY = _SessionGuardPolicy()


def _missing_turn_messages(_svc: Any, params: dict[str, Any]) -> bool:
    return not params.get("messages") and not params.get("message")


def _run_session_mutation_guard(
    service: Any, invoke: Callable[[dict[str, Any]], dict[str, Any]], params: dict[str, Any] | None,
    *, policy: _SessionGuardPolicy = _DEFAULT_SESSION_GUARD_POLICY) -> dict[str, Any]:
    params = _normalize_session_params(params)
    if policy.skip_when is not None and policy.skip_when(service, params):
        return invoke(params)
    from service.api import MemoryWriteAPI
    fs = service._write_api._fs if isinstance(service._write_api, MemoryWriteAPI) else None
    if not service._use_sql and service._write_api is None:
        manager = service.get_session_manager()
        fs = manager._get_context_fs() if callable(manager._get_context_fs) else service._get_context_fs()
        if fs is None:
            return invoke(params)
        manager._get_context_fs = lambda: fs
    if (not service._use_sql and not callable(getattr(type(fs), "session_mutation_lock", None))
            and not callable(getattr(type(fs), "session_recovery_lock", None))):
        return invoke(params)
    from fs.sql_adapter.session_mutation import SessionMutationLostError
    ctx = params.get("_ctx") or service.build_context(params)
    acknowledged = None
    try:
        with service._session_mutation_scope(ctx, refresh=policy.refresh) as guard:
            if (guard is not None and policy.allow_identity_lock_wait_for_sync_requests
                    and callable(getattr(guard, "identity_lock", None))):
                from service.extraction_retry import background_retry_running
                if (not background_retry_running() and (
                        extract_client_request_id(params)
                        or service._param_bool(params, "wait", "wait", default=False))):
                    guard.wait_for_identity_lock = True
            if guard is not None and policy.force_request_wait_when_guarded:
                params = {**params, "wait": True}
            result = invoke({**params, "_ctx": ctx})
            # A durable receipt may already acknowledge the request.
            if result.get("accepted") is True:
                acknowledged = result
            if guard is not None:
                guard.ensure_owned()
                if (policy.save_state
                        and result.get("ok", True)
                        and not service.get_session_manager().save_session_state(ctx.session_id, ctx)):
                    raise RecoveryNeedsConfirmationError("session source checkpoint was not acknowledged")
            acknowledged = result
        if guard is not None and guard.post_commit_drain:
            drain = service.drain_outbox_sync(account_id=ctx.account_id)
            if "drain" in result:
                result["drain"] = drain
        return result
    except SessionMutationBusyError as exc:
        return {"ok": False, "status": "processing", "retryable": True,
                "accepted": False, **error_fields(exc)}
    except WriteCompletionUnconfirmedError as exc:
        proof = normalize_write_result(acknowledged or {}, safe_client_request_id(params))
        return {
            "ok": False, "status": "needs_confirmation", "request_status": "NEEDS_CONFIRMATION",
            "retryable": False, "error": str(exc), "accepted": proof["accepted"],
            "source_status": proof["source_status"], "semantic_status": proof["semantic_status"],
            "projection_status": proof["projection_status"], **error_fields(exc, proof["request_id"]),
        }
    except (SessionMutationLostError, RecoveryNeedsConfirmationError) as exc:
        return {"ok": False, "status": "needs_confirmation", "retryable": False, "error": str(exc)}


def _guard_session_mutation(function=None, *, policy: _SessionGuardPolicy = _DEFAULT_SESSION_GUARD_POLICY):
    """Acquire ownership before reading or changing the cached session source."""
    if function is None:
        return partial(_guard_session_mutation, policy=policy)

    @wraps(function)
    def guarded(self, params):
        return _run_session_mutation_guard(self, partial(function, self), params, policy=policy)
    return guarded

# Fallback archive-trim safety margin used only when incoming messages cannot
# be aligned with the session buffer.  It preserves a likely in-flight
# user/assistant turn that has not reached after_turn yet.
_ARCHIVE_TRIM_UNMATCHED_TAIL_MARGIN = 2
# User-accepted replay-protection window. Sessions exceeding this many
# completed semantic turns may replay a tombstone that has aged out.

# The enabled Compose code-memory mode bypasses these generic read-side
# operations.  Keep this projection fixed and content-free because the Claude
# plugin uses it as a fail-closed response handshake.
_CODE_MEMORY_ONLY_SKIPPED_GENERIC_STEPS = (
    "topic_detection",
    "profile",
    "archives",
    "ordinary_memory_working_set",
    "session_state",
    "pending_injection",
    "message_trimming",
)


def _public_result_mapping(value: object, *, operation: str) -> dict[str, Any]:
    """Validate the thin facade's serializable mapping result."""

    if not isinstance(value, Mapping):
        raise RuntimeError(f"{operation} returned an invalid result")
    result: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise RuntimeError(f"{operation} returned an invalid result")
        result[key] = item
    return result


def _code_memory_only_requested(params: Mapping[str, Any]) -> bool:
    """Read the Compose opt-in without coercing untrusted JSON values."""

    if "code_memory_only" not in params:
        return False
    value = params["code_memory_only"]
    if not isinstance(value, bool):
        raise ValidationError("code_memory_only", "must be a boolean")
    return value


# ---------------------------------------------------------------------------
# Helpers (stateless, reusable)
# ---------------------------------------------------------------------------

def _uses_shared_agfs(cfg: OgMemConfig) -> bool:
    return cfg.storage_backend == "agfs" and cfg.shared_spaces_enabled


def _storage_selection(cfg: OgMemConfig) -> tuple[str, bool]:
    return validate_storage_backend(cfg.storage_backend), _uses_shared_agfs(cfg)


def _check_shared_agfs_storage(cfg):
    if not _uses_shared_agfs(cfg):
        return
    from pyagfs.exceptions import AGFSClientError

    from fs.agfs_adapter.agfs_context_fs import _is_not_found_error

    client = create_agfs_client(cfg, http_client_class=AGFSClient)
    prefix = cfg.agfs_mount_prefix.rstrip("/")

    def names(path):
        try:
            return {entry["name"] for entry in client.ls(path)}
        except AGFSClientError as exc:
            if _is_not_found_error(exc):
                return set()
            raise

    def require_migration():
        raise ValueError(
            "shared_spaces.enabled requires an AGFS namespace without legacy data; "
            "migrate and verify accounts, keys, memories and sessions before enabling shared spaces"
        )

    # SQL becomes authoritative for identities and node/session metadata.
    if "accounts.json" in names(f"{prefix}/_system"):
        require_migration()
    for account in names(f"{prefix}/accounts"):
        path = f"{prefix}/accounts/{account}"
        children = names(path)
        if children & {"users", "agents", "resources", "sessions"}:
            require_migration()
        if "_system" in children and names(f"{path}/_system") & {"users.json", "agents.json"}:
            require_migration()


def _serialize_lazy_initialization(attribute: str, *, check_cached_storage: bool = False):
    """Serialize initialization and validate cached stores that skip backend dispatch."""
    def _decorate(method):
        @wraps(method)
        def _wrapped(self, *args, **kwargs):
            cached = getattr(self, attribute, None)
            if cached is None:
                with self._init_lock:
                    cached = getattr(self, attribute, None)
                    admission = getattr(self, "_admission", None)
                    if (admission is not None and cached is None
                            and attribute in {"_sql_pool", "_vector_index", "_trace_event_store", "_feedback_store", "_scene_manager"}):
                        with admission.scope(write=True):
                            return method(self, *args, **kwargs)
                    if cached is None or not check_cached_storage:
                        return method(self, *args, **kwargs)
            if check_cached_storage:
                self._require_configured_sql_ready()
                return cached
            return method(self, *args, **kwargs)

        return _wrapped

    return _decorate


def _attribute_request_usage(method):
    """Attribute synchronous provider calls to the request tenant owner."""
    @wraps(method)
    def _wrapped(self, params=None, *args, **kwargs):
        ctx = params.get("_ctx") if isinstance(params, dict) else None
        if (ctx is None and isinstance(params, dict) and getattr(getattr(self, "_cfg", None), "billing_enabled", False)
                and not (method.__name__ == "compose" and _code_memory_only_requested(params))):
            ctx = self.build_context(params)
            params = {**params, "_ctx": ctx}
        if not isinstance(ctx, RequestContext):
            return method(self, params, *args, **kwargs)
        with request_usage_scope(ctx), billing_scope(ctx, stage=method.__name__):
            return method(self, params, *args, **kwargs)

    return _wrapped


def _run_with_usage_scope(ctx: RequestContext, target, *args, billing_ctx=None, stage=None, transport=None):
    bctx = billing_ctx if billing_ctx is not None else ctx
    with request_usage_scope(ctx), billing_scope(bctx, stage=stage, transport=transport):
        return target(*args)


def _billing_messages_chars(messages) -> int:
    total = 0
    for msg in messages or ():
        content = msg.get("content", "") if isinstance(msg, dict) else getattr(msg, "content", "")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    total += len(part["text"])
    return total


def _runtime_billing(service, ctx):
    cfg = getattr(service, "_cfg", None)
    if not getattr(cfg, "billing_enabled", False) or ctx is None:
        return None
    return service.get_billing_service()


def _service_billing_check_quota(service, ctx: RequestContext | None, meter_key: str):
    billing = _runtime_billing(service, ctx)
    if billing is not None:
        return billing.check_quota(ctx, meter_key)
    return None


def _service_billing_record(
    service,
    *,
    meter_key: str,
    stage: str,
    ctx: RequestContext | None,
    input_units: int = 0,
    unit_name: str = "call",
    sub_operation: str = "*",
    idempotency_key: str | None = None,
    metadata: dict | None = None,
) -> None:
    billing = _runtime_billing(service, ctx)
    if billing is None:
        return
    billing.record_operation(
        meter_key=meter_key,
        stage=stage,
        ctx=ctx,
        input_units=input_units,
        unit_name=unit_name,
        sub_operation=sub_operation,
        idempotency_key=idempotency_key,
        metadata=metadata,
    )


def _archive_billing_options(service, ctx: RequestContext, stage: str) -> dict:
    if not getattr(getattr(service, "_cfg", None), "billing_enabled", False):
        return {}
    billing_ctx = copy_billing_context(ctx)

    def bill_archive(archive_id, snapshot):
        _service_billing_record(
            service, meter_key=MeterKey.OP_MEMORY_WRITE, stage=stage, ctx=billing_ctx,
            input_units=_billing_messages_chars(snapshot), unit_name="chars",
            idempotency_key=f"{stage}:{archive_id}",
        )

    return {
        "on_archived": bill_archive,
        "before_background": lambda: _service_billing_check_quota(service, ctx, MeterKey.OP_MEMORY_WRITE),
    }


class _DisposeOperationLease:
    """Release only this dispose call's operation and flag, exactly once."""

    def __init__(self, buffer):
        self.buffer = buffer
        self.worker_owned = False
        self._owns_dispose = False
        self._released = False

    def claim_dispose(self):
        with self.buffer.extraction_lock:
            self.buffer.dispose_in_progress = True
            self._owns_dispose = True

    def release(self, *, local=False):
        with self.buffer.extraction_lock:
            if self._released or (local and self.worker_owned):
                return
            self._released = True
            if self._owns_dispose:
                self.buffer.dispose_in_progress = False
            self.buffer.end_operation()


def extract_content_text(content) -> str:
    """Extract text from message content (string or structured blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                parts.append(block.get("text", ""))
            elif isinstance(block, str):
                parts.append(block)
        return " ".join(parts).strip()
    return str(content)


def _message_diag(messages) -> list[dict]:
    """Return compact message fingerprints for extraction diagnostics."""
    import hashlib

    diag = []
    for idx, msg in enumerate(messages):
        if isinstance(msg, dict):
            role = msg.get("role", "")
            content = extract_content_text(msg.get("content", ""))
            msg_id = msg.get("id", "")
            created_at = msg.get("created_at", "")
        else:
            role = getattr(msg, "role", "")
            content = extract_content_text(getattr(msg, "content", ""))
            msg_id = getattr(msg, "id", "")
            created_at = getattr(msg, "created_at", "")

        digest = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()[:12]
        diag.append({
            "i": idx,
            "role": role,
            "chars": len(content),
            "sha": digest,
            "id": msg_id,
            "created_at": str(created_at) if created_at else "",
        })
    return diag


def extract_content_and_tool_calls(content) -> dict:
    """Extract text AND tool call metadata from message content.

    Returns:
        {"text": str, "tool_calls": list[dict]}
    """
    from extraction.tool_collector import parse_message_parts
    return parse_message_parts(content)


def extract_query(messages: list[dict]) -> str:
    """Build a search query from the last 3 user messages."""
    user_texts = []
    for msg in messages:
        if msg.get("role") == "user":
            text = extract_content_text(msg.get("content", ""))
            if text:
                user_texts.append(text)
    return "\n".join(user_texts[-3:]).strip()


def _message_role_content(msg) -> tuple[str, str]:
    if isinstance(msg, dict):
        role = str(msg.get("role", ""))
        content = extract_content_text(msg.get("content", ""))
    else:
        role = str(getattr(msg, "role", ""))
        content = extract_content_text(getattr(msg, "content", ""))
    return role, content


def _seed_hit_to_working_set_item(hit: SeedHit) -> dict:
    return {
        "uri": hit.uri,
        "category": hit.category or "memory",
        "abstract": hit.abstract or "",
        "overview": "",
        "content": "",
        "metadata": hit.metadata or {},
        "score": hit.score,
    }


def _retrieved_block_to_seed_hit(hit) -> SeedHit:
    metadata = {"source": "prefetch"}
    source_metadata = getattr(hit, "metadata", None) or {}
    if source_metadata.get("scene_expanded"):
        metadata["scene_expanded"] = True
    if unit_key := memory_unit_key(getattr(hit, "metadata", None)):
        metadata["unit_key"] = unit_key
    return SeedHit(
        uri=getattr(hit, "uri", "") or "",
        score=float(getattr(hit, "score", 0.0) or 0.0),
        level=2,
        category=getattr(hit, "category", "") or "memory",
        abstract=(
            getattr(hit, "abstract", None)
            or getattr(hit, "overview", None)
            or getattr(hit, "content_excerpt", None)
            or ""
        ),
        metadata=metadata,
    )


def _find_last_message_sequence_start(messages: list, sequence: list) -> int | None:
    """Find the last contiguous occurrence of sequence inside messages."""
    if not messages or not sequence or len(sequence) > len(messages):
        return None

    haystack = [_message_role_content(msg) for msg in messages]
    needle = [_message_role_content(msg) for msg in sequence]
    last_start = len(haystack) - len(needle)
    for start in range(last_start, -1, -1):
        if haystack[start:start + len(needle)] == needle:
            return start
    return None


def _find_last_message_subsequence_start(messages: list, sequence: list) -> int | None:
    """Find the start of the last ordered occurrence, allowing interleaving."""
    if not messages or not sequence or len(sequence) > len(messages):
        return None

    haystack = [_message_role_content(msg) for msg in messages]
    needle = [_message_role_content(msg) for msg in sequence]
    needle_index = len(needle) - 1
    matched_start = None
    for index in range(len(haystack) - 1, -1, -1):
        if haystack[index] != needle[needle_index]:
            continue
        matched_start = index
        needle_index -= 1
        if needle_index < 0:
            return matched_start
    return None


def _bounded_message_count(value, max_count: int) -> int:
    try:
        count = int(value or 0)
    except (TypeError, ValueError):
        count = 0
    return max(0, min(count, max_count))


def _update_extraction_summary(existing_summary: str, write_result: dict, max_chars: int = 2000) -> str:
    """Append new candidate abstracts to the extraction summary.

    Simple concatenation strategy: keep [{category}] {abstract} lines,
    truncate to max_chars (oldest entries dropped when exceeded).

    Args:
        existing_summary: Current summary text from previous extractions
        write_result: Dict from commit_session() with "plans" list
        max_chars: Maximum summary length in chars (~500 tokens)

    Returns:
        Updated summary string
    """
    plans = write_result.get("plans", [])
    new_lines = []
    for plan in plans:
        if plan.get("action") == "skip":
            continue
        uri = plan.get("target_uri", "")
        # Extract category and routing_key from URI for context
        parts = uri.rstrip("/").split("/")
        category = parts[-2] if len(parts) >= 2 else ""
        slug = parts[-1] if parts else ""
        new_lines.append(f"[{category}] {slug}")

    if not new_lines:
        return existing_summary

    combined = existing_summary + "\n" + "\n".join(new_lines) if existing_summary else "\n".join(new_lines)

    # Truncate to max_chars, keeping newest entries
    if len(combined) > max_chars:
        combined = combined[-max_chars:]

    return combined


def _positive_int(value: object, default: int) -> int:
    try:
        resolved = int(value)
    except (TypeError, ValueError):
        return default
    return resolved if resolved > 0 else default


def _summary_max_chars(config: OgMemConfig, params: dict | None = None, default: int = 2000) -> int:
    """Resolve request-level summary trim overrides before falling back to config."""
    config_value = _positive_int(getattr(config, "summary_max_chars", default), default)
    request_value = None if params is None else params.get("summaryMaxChars")
    if request_value is not None:
        return _positive_int(request_value, config_value)
    return config_value


def _trim_summary(summary: str, max_chars: int) -> str:
    """Trim summary text explicitly, keeping the newest tail when oversized."""
    if not summary:
        return ""
    if len(summary) <= max_chars:
        return summary
    return summary[-max_chars:]


def _short_term_index_mode(params: dict | None = None) -> str:
    """Normalize compact short-term index mode for Phase 1 backend handling."""
    raw_value = None if params is None else params.get("shortTermIndexMode")
    if raw_value is None:
        return "sync"
    normalized = str(raw_value).strip().lower()
    if normalized in {"async", "off"}:
        return normalized
    return "sync"


def _parse_session_time(created_at: object) -> object | None:
    if not created_at:
        return None
    try:
        if isinstance(created_at, str):
            return _dt.fromisoformat(created_at.replace("Z", "+00:00"))
        if isinstance(created_at, (int, float)):
            return _dt.fromtimestamp(created_at)
        return created_at
    except Exception as exc:
        logger.warning("failed to parse session_time created_at=%s: %s", created_at, exc)
        return None


_DATE_FROM_CONTENT = _re.compile(
    r"\[group chat conversation:\s*(.+?)\]", _re.IGNORECASE
)


def _extract_date_from_content(content: str):
    """Parse date from message content like '[group chat conversation: 1:56 pm on 8 May, 2023]'."""
    m = _DATE_FROM_CONTENT.search(content or "")
    if not m:
        return None
    date_str = m.group(1).strip()
    if " on " in date_str:
        date_part = date_str.rsplit(" on ", 1)[-1]
    else:
        date_part = date_str
    try:
        return _dt.strptime(date_part.strip(), "%d %B, %Y")
    except ValueError:
        pass
    return None




# ---------------------------------------------------------------------------
# Archive helpers (stateless, testable)
# ---------------------------------------------------------------------------

def build_archive_refs(
    entries: list[ArchiveEntry],
    budget: TokenBudget,
) -> tuple[list[ArchiveRef], list[ArchiveRef]]:
    """Build distance-tiered archive references within token budget.

    Sorting: newest first (by created_at descending).
    Tier 1: Latest archive gets full overview.
    Tier 2: Remaining archives get abstract only, budget-truncated
            (oldest dropped first when budget exceeded).

    Args:
        entries: List of ArchiveEntry objects from SessionArchiveStore
        budget: Token budget for assembly

    Returns:
        Tuple of (latest_archives, pre_archives)
    """
    if not entries:
        return [], []

    # Sort by created_at descending (newest first)
    sorted_entries = sorted(
        entries,
        key=lambda e: e.created_at or "",
        reverse=True,
    )

    archive_budget = budget.archive_limit

    # Tier 1: Latest archive gets full overview
    latest = sorted_entries[0]
    overview_text = latest.overview or ""
    overview_tokens = len(overview_text) // 4

    latest_ref = ArchiveRef(
        archive_id=latest.archive_id,
        archive_uri=f"archive://{latest.session_id}/{latest.archive_id}",
        abstract=latest.abstract or "",
        overview=overview_text,
        tokens=overview_tokens,
    )
    latest_refs = [latest_ref]
    used_tokens = overview_tokens

    # Tier 2: Remaining archives get abstract only
    # Budget-truncated: iterate newest→oldest, stop when budget exceeded
    # (oldest entries are naturally dropped first)
    pre_refs: list[ArchiveRef] = []
    for entry in sorted_entries[1:]:
        abstract_text = entry.abstract or ""
        abstract_tokens = len(abstract_text) // 4

        if used_tokens + abstract_tokens > archive_budget:
            break

        pre_refs.append(ArchiveRef(
            archive_id=entry.archive_id,
            archive_uri=f"archive://{entry.session_id}/{entry.archive_id}",
            abstract=abstract_text,
            overview=None,
            tokens=abstract_tokens,
        ))
        used_tokens += abstract_tokens

    return latest_refs, pre_refs


# ---------------------------------------------------------------------------
# MemoryService — warm singleton holding initialized resources
# ---------------------------------------------------------------------------

class MemoryService:
    """Transport-agnostic oG-Memory service.

    Holds lazy-initialized LLM, ReadAPI, WriteAPI instances.
    Each handler method accepts a plain dict and returns a plain dict.
    """

    # A cache here is initialized at service startup and invalidated after maintenance.
    # None denotes a factory that constructs an adapter on every call.
    _business_storage_factories = {
        "_get_context_fs": "_migration_context_fs",
        "_get_shared_vector_index": "_vector_index",
        "_get_shared_projection_index": "_projection_index",
        "_get_trace_event_store": "_trace_event_store",
        "_get_feedback_store": "_feedback_store",
        "_get_archive_store": "_archive_store",
        "_get_outbox_store": None,
        "_get_relation_store": None,
        "_create_tool_result_store": None,
    }

    def _admitted_storage_factories(self):
        # The business-native transport is cached separately from control-plane access.
        return {**self._business_storage_factories, "_get_agfs_client": "_native_agfs_client"}

    def __init__(
        self, config: OgMemConfig | None = None, tool_result_store=None,
        *, scene_manager=None, scene_ranker=None, scene_source=None, admission=None,
        defer_start=False,
    ):
        cfg = config or get_config()
        self._startup_storage_selection = _storage_selection(cfg)
        if cfg.sql_worker_connection_string and (cfg.storage_backend == "sql" or cfg.shared_spaces_enabled):
            from fs.sql_adapter.resource_identity import validate_sql_role_targets
            validate_sql_role_targets(cfg)
        _check_shared_agfs_storage(cfg)
        self._cfg = cfg
        self._provider_cfg = ProviderConfig.from_ogmem_config(cfg)

        self._agfs_base_url = cfg.agfs_base_url
        self._native_agfs_client = None
        self._mount_prefix = cfg.agfs_mount_prefix
        self._default_account_id = cfg.account_id
        self._default_user_id = cfg.user_id
        self._default_agent_id = cfg.agent_id

        self._llm = None
        self._decision_client = None
        self._session_mgr: SessionManager | None = None
        self._sql_pool = None  # Shared pool for all SQL stores
        self._tenant_session_managers = {}
        self._sql_worker_pool = None
        self._tenant_purge_service = None

        # Shared embedding provider for the read API and outbox worker.
        self._embedder = None
        self._model_usage_store = None
        self._billing_service = None
        self._billing_paused = False
        # Candidate-local retrieval owns a distinct provider client whose
        # embedding-result cache is disabled.  It deliberately shares no
        # vectors or corpus state with the durable read/outbox path.
        self._candidate_code_embedder = None
        self._bm25_index_lock = threading.Lock()
        self._outbox_stop = threading.Event()
        self._outbox_wakeup = threading.Event()
        self._shutdown_lock = threading.Lock()
        self._extraction_retry = ExtractionRetryWorker(self)
        self._extraction_discovery = None
        self._control_store = None
        self._key_manager = None
        self._auth = None
        self._audit = None
        self._tenant_admin = None
        self._internal_tool_usage = InternalToolUsageTracker(
            max_rounds_per_session=_positive_int(
                os.environ.get("OGMEM_TOOL_USAGE_MAX_ROUNDS"),
                1000,
            )
        )
        self._internal_tool_usage_store = None
        self._pending_tool_usage_snapshots: dict[str, dict] = {}
        self._pending_tool_usage_lock = threading.Lock()
        self._retrieval_monitoring: dict[tuple[str, str], dict[str, Any]] = {}
        self._retrieval_monitoring_lock = threading.Lock()
        self._init_lock = threading.RLock()
        self._configured_tool_result_store = tool_result_store
        self._tool_result_source_attestation_key = os.urandom(32)
        self._admission = admission
        self._restart_migration_workers = set()
        self._reset_business_resources(scene_manager=scene_manager, scene_ranker=scene_ranker, scene_source=scene_source)
        if admission is not None:
            from service.migration.service_admission import install
            install(self, admission)
        if not defer_start and (admission is None or admission.store.status() is None):
            if getattr(self._cfg, "billing_enabled", False):
                self.get_billing_service()
            if getattr(self._cfg, "tool_result_externalization_enabled", False):
                self._initialize_tool_result_externalization(tool_result_store)
            if self._cfg.skill_sedimentation_enabled:
                self._start_skill_sedimentation_worker()
            if self._cfg.shared_spaces_enabled:
                self._start_space_worker()

    def _reset_business_resources(self, *, scene_manager=None, scene_ranker=None, scene_source=None):
        from core.dreaming_evidence import enabled
        from retrieval.access_tracker import AccessTracker

        self._dreaming_access = AccessTracker(
            fs_factory=(lambda: self._get_context_fs()) if enabled() else None,
            record_scope=self._admission.access_stats_scope if self._admission is not None else None,
            default_context=RequestContext(self._default_account_id, self._default_user_id,
                                           self._default_agent_id, "", "dreaming-access"),
        )
        for attribute in self._business_storage_factories.values():
            if attribute is not None:
                setattr(self, attribute, None)
        self._write_api = None
        self._journal_write_apis = {}
        self._read_api = None
        self._agfs_fts = None
        self._code_resource_lifecycle_service: CodeResourceLifecycleService | None = None
        self._code_workspace_sync_service: CodeWorkspaceSyncService | None = None
        self._code_retrieval_service: CodeRetrievalService | None = None
        self._code_file_edit_service: CodeFileEditService | None = None
        self._tool_output_filter_service: ToolOutputFilterService | None = None
        self._skill_sedimentation_service = None
        self._skill_sedimentation_worker = None
        self._skill_sedimentation_thread: threading.Thread | None = None
        self._lexical_index = None
        self._lexical_backfill = None
        self._graph_component_cache = None
        self._bm25_index: Bm25Index | None = None
        self._outbox_thread: threading.Thread | None = None
        self._outbox_listener = None
        self._space_repository = None
        self._space_content_store = None
        self._space_worker = None
        self._scene_manager = scene_manager
        self._scene_ranker = scene_ranker
        self._scene_source = scene_source
        self._scene_service = None
        self._tool_result_store = None
        self._tool_result_externalizer = None
        self._tool_result_turn_ledger = None
        self._tool_result_io_runner = None
        self._tool_result_governance = None

    def _pause_for_migration(self, deadline):
        def remaining():
            return max(0, deadline - monotonic())

        workers = self._restart_migration_workers
        if self._outbox_thread is not None:
            workers.add('outbox')
        if self._scene_manager is not None and self._scene_manager.running:
            workers.add('scene')
        if getattr(self._code_workspace_sync_service, '_scheduler', None) is not None:
            workers.add('code_sync')
        if not self._drain_service_resources(remaining):
            return False
        self._checkpoint_sessions_for_maintenance()
        return self._close_retrieval_resources(remaining, for_migration=True) and monotonic() <= deadline

    def _refresh_after_migration(self):
        """Reopen business adapters lazily after maintenance."""
        gate = self._admission.store
        active = gate.status()
        if active is None:
            raise MaintenanceError('cache refresh requires active maintenance')
        self._reset_business_resources()
        outcome = gate.outcome(active['id']) if active['mode'] == 'import' else None
        if outcome and outcome['phase'] in {'succeeded', 'restored'}:
            self._session_mgr = None
            self._tenant_session_managers.clear()
            self._extraction_retry = ExtractionRetryWorker(self)
            self._extraction_discovery = None

    def _resume_after_migration(self):
        if getattr(self, "_billing_paused", False):
            if not self._stop_billing(5.0):
                return False
            self._billing_paused = False
        if getattr(self._cfg, "billing_enabled", False):
            self.get_billing_service()
        self._outbox_stop.clear()
        self._extraction_retry._stop.clear()
        if self._extraction_discovery is not None:
            self._extraction_retry.start_discovery(self._extraction_discovery)
        if self._cfg.tool_result_externalization_enabled:
            self._initialize_tool_result_externalization(self._configured_tool_result_store)
        if self._cfg.shared_spaces_enabled:
            self._start_space_worker()
        if self._cfg.skill_sedimentation_enabled:
            self._start_skill_sedimentation_worker()
        self.start_extraction_recovery()
        if self._tenant_purge_enabled() and self._cfg.billing_storage_backend != "agfs":
            self.get_tenant_purge_service()
        workers = self._restart_migration_workers
        if 'code_sync' in workers:
            self._get_code_workspace_sync_service().start()
            workers.remove('code_sync')
        if 'scene' in workers:
            self._ensure_scene_runtime()
            self._scene_manager.start()
            workers.remove('scene')
        if 'outbox' in workers:
            self._start_outbox_worker()
            workers.remove('outbox')

    def _launch_migration_background(self, target, *, args=(), name=None):
        admission = getattr(self, "_admission", None)
        if admission is not None:
            return admission.launch(target, args=args, name=name)
        options = {"args": args} if args else {}
        thread = threading.Thread(target=target, daemon=True, name=name, **options)
        thread.start()
        return thread

    def _migration_background(self, function):
        admission = getattr(self, "_admission", None)
        return admission.wrap(function) if admission is not None else function

    def _guard_storage(self, value):
        admission = getattr(self, "_admission", None)
        return admission.guard(value, mount_prefix=self._mount_prefix) if admission is not None else value

    @_serialize_lazy_initialization("_space_repository")
    def get_space_repository(self):
        from server.auth import ControlPlaneDisabledError
        from server.space_repository import SpaceRepository

        if not self._cfg.shared_spaces_enabled:
            raise ControlPlaneDisabledError("Enable shared_spaces.enabled to use shared memory")
        if self._space_repository is None:
            self.get_control_plane_store()
            self._space_repository = SpaceRepository(
                self._get_shared_sql_pool(), content_store=self._get_space_content_store(),
            )
            self._space_repository._migration_admission = getattr(self, '_admission', None)
        return self._space_repository

    @_serialize_lazy_initialization("_space_worker")
    def _start_space_worker(self):
        from service.space_lifecycle import SpaceMemoryWorker

        if self._space_worker is None:
            self._space_worker = SpaceMemoryWorker(
                self.get_space_repository(), self.get_llm(),
                evaluate_billing_quota=self._evaluate_billing_quota if self._cfg.billing_enabled else None,
            )
            self._space_worker.start()
            self._start_outbox_worker()

    def get_shared_memory_retrieval(self, mode="hybrid"):
        from service.shared_memory import SharedMemoryRetrievalService

        repository = self.get_space_repository()
        semantic = mode in ("hybrid", "semantic")
        return SharedMemoryRetrievalService(
            repository,
            vector_index=self._get_shared_vector_index() if semantic else None,
            embedder=self._get_shared_embedder() if semantic else None,
        )

    def search_shared_memory(
        self, ctx: RequestContext, *, query: str, space_ids: list[str],
        kind: str | None = None, top_k: int = 10, max_context_tokens: int = 4096,
        mode: str = "hybrid", limit: int | None = None, cursor: str | None = None,
    ) -> dict:
        with request_usage_scope(ctx), billing_scope(ctx, stage="shared_memory_search"):
            _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_SEARCH)
            result = self.get_shared_memory_retrieval(mode).search(
                ctx, query=query, space_ids=space_ids, kind=kind,
                top_k=top_k, max_context_tokens=max_context_tokens,
                mode=mode, limit=limit, cursor=cursor,
            )
            _service_billing_record(
                self, meter_key=MeterKey.OP_MEMORY_SEARCH, stage="shared_memory_search", ctx=ctx,
                input_units=1, unit_name="query", metadata={"space_count": len(space_ids), "mode": mode},
            )
            return result

    @property
    def _use_sql_metadata(self) -> bool:
        return self._use_sql or _uses_shared_agfs(self._cfg)

    @_serialize_lazy_initialization("_space_content_store", check_cached_storage=True)
    def _get_space_content_store(self):
        if _uses_shared_agfs(self._cfg):
            if self._space_content_store is None:
                from core.dreaming_evidence import enabled
                from fs.agfs_adapter.space_bridge import AGFSSpaceBridge

                self._space_content_store = AGFSSpaceBridge(
                    pool=self._get_shared_sql_pool(),
                    client=self._get_agfs_client(),
                    mount_prefix=self._mount_prefix,
                    dreaming_enabled=enabled(),
                )
            return self._space_content_store
        return None

    def _create_tool_result_store(self, store=None):
        """Create only the Artifact Store, without enabling message governance."""
        if store is not None:
            return store
        if self._use_sql:
            from features.tool_result_externalization.store_sql import (
                SQLToolResultArtifactStore,
            )

            return SQLToolResultArtifactStore(pool=self._get_shared_sql_pool())
        self._require_configured_sql_ready()
        if _HAS_AGFS:
            from features.tool_result_externalization.store_agfs import (
                AGFSToolResultArtifactStore,
            )

            return AGFSToolResultArtifactStore(
                self._get_agfs_client(),
                mount_prefix=self._mount_prefix,
            )
        raise RuntimeError("no configured SQL or AGFS artifact backend")

    def _get_tool_result_cleanup_store(self):
        """Lazily open the Store for explicit Session cleanup while disabled."""
        from features.tool_result_externalization.store_base import (
            UnavailableToolResultArtifactStore,
        )

        with self._init_lock:
            if (
                self._tool_result_store is None
                or isinstance(
                    self._tool_result_store,
                    UnavailableToolResultArtifactStore,
                )
            ):
                self._tool_result_store = self._create_tool_result_store(
                    self._configured_tool_result_store,
                )
            return self._tool_result_store

    def _initialize_tool_result_externalization(self, store=None) -> None:
        """Build the optional component graph without changing the service factory."""
        from features.tool_result_externalization.externalizer import (
            BoundedDaemonIORunner,
            ToolResultExternalizer,
        )
        from features.tool_result_externalization.normalizer import ToolResultNormalizer
        from features.tool_result_externalization.policy import ToolResultPolicy
        from features.tool_result_externalization.store_base import (
            UnavailableToolResultArtifactStore,
        )
        from features.tool_result_externalization.synopsis import ToolResultSynopsisBuilder

        try:
            store = self._create_tool_result_store(store)
        except Exception as exc:
            logger.warning("tool-result artifact store initialization failed: %s", exc)
            store = UnavailableToolResultArtifactStore(exc)
        self._tool_result_store = store
        self._tool_result_io_runner = BoundedDaemonIORunner()
        self._tool_result_externalizer = ToolResultExternalizer(
            ToolResultNormalizer(),
            ToolResultPolicy(self._cfg.tool_result_single_chars),
            ToolResultSynopsisBuilder(self._cfg.tool_result_synopsis_max_chars),
            store,
            retry_attempts=self._cfg.tool_result_retry_attempts,
            write_timeout_ms=self._cfg.tool_result_write_timeout_ms,
            summary_per_artifact_chars=self._cfg.tool_result_synopsis_max_chars,
            summary_per_turn_chars=self._cfg.tool_result_stub_summary_turn_chars,
            source_attestation_key=self._tool_result_source_attestation_key,
            io_runner=self._tool_result_io_runner,
        )
        from features.tool_result_externalization.turn_ledger import (
            ToolResultTurnLedger,
        )

        self._tool_result_turn_ledger = ToolResultTurnLedger(
            self._tool_result_source_attestation_key,
        )
        from features.tool_result_externalization.governance_service import (
            ToolResultGovernanceService,
        )

        self._tool_result_governance = ToolResultGovernanceService(
            config=self._cfg,
            externalizer=self._tool_result_externalizer,
            store_provider=lambda: self._tool_result_store,
            turn_ledger=self._tool_result_turn_ledger,
            io_runner=self._tool_result_io_runner,
            source_attestation_key=self._tool_result_source_attestation_key,
            session_manager_provider=self.get_session_manager,
            context_builder=self.build_context,
        )
        self._tool_result_governance.initialize_cache_delay()

    @property
    def _use_sql(self) -> bool:
        return self._cfg.storage_backend == "sql"

    def _checked_storage_backend(self) -> str:
        selection = _storage_selection(self._cfg)
        if selection != self._startup_storage_selection:
            raise _StorageUnavailable("Storage backend changed. Please restart the service to apply the new configuration.")
        return selection[0]

    def _select_agfs_backend(self) -> bool:
        return self._checked_storage_backend() == "agfs" and _HAS_AGFS

    def _require_configured_sql_ready(self) -> None:
        """Check required SQL storage or shared metadata before dispatching a store."""
        self._checked_storage_backend()
        if not self._use_sql_metadata:
            return
        if not _HAS_SQL:
            raise _StorageUnavailable("SQL backend configured but SQL adapter is unavailable")
        if not (self._cfg.sql_connection_string or "").strip():
            raise _StorageUnavailable("SQL backend configured but sql_connection_string is empty")

    def _get_shared_sql_pool(self, *, deadline=None):
        """Create the shared pool within the caller's optional acquisition budget."""
        if self._sql_pool is not None:
            self._require_configured_sql_ready()
            return self._sql_pool
        from fs.sql_adapter.pool import SharedConnectionPool, remaining_seconds
        acquired = (self._init_lock.acquire() if deadline is None
                    else self._init_lock.acquire(timeout=remaining_seconds(deadline)))
        if not acquired:
            raise TimeoutError("SQL pool initialization deadline elapsed")
        try:
            self._require_configured_sql_ready()
            if self._sql_pool is None and _HAS_SQL and self._cfg.sql_connection_string:
                schema_dsn = self._cfg.sql_schema_connection_string
                schema_options = {"schema_connection_string": schema_dsn} if schema_dsn else {}
                self._sql_pool = SharedConnectionPool(
                    connection_string=self._cfg.sql_connection_string,
                    pool_size=self._cfg.sql_pool_size,
                    dialect=self._cfg.sql_dialect,
                    deadline=deadline,
                    enforce_db_isolation=self._cfg.tenancy_enforce_db_isolation,
                    schema_grant_roles=self._sql_runtime_roles(),
                    **schema_options,
                )
            return self._sql_pool
        finally:
            self._init_lock.release()

    def _get_context_fs(self):
        if getattr(self, '_admission', None) is None:
            return self._create_context_fs()
        with self._init_lock:
            if self._migration_context_fs is None:
                self._migration_context_fs = self._guard_storage(self._create_context_fs())
            else:
                self._require_configured_sql_ready()
            return self._migration_context_fs

    def _create_context_fs(self):
        """Create the appropriate ContextFS implementation based on config."""
        content_store = self._get_space_content_store()
        if content_store is not None:
            return content_store
        from core.dreaming_evidence import enabled

        dreaming_enabled = enabled()
        if self._use_sql:
            pool = self._get_shared_sql_pool()
            return SQLContextFS(
                pool=pool,
                dreaming_enabled=dreaming_enabled,
            )
        if self._select_agfs_backend():
            client = self._get_agfs_client()
            return AGFSContextFS(
                client=client, mount_prefix=self._mount_prefix, dreaming_enabled=dreaming_enabled,
                on_node_change=self._on_agfs_node_change if self._cfg.retrieval_uses_agfs_fts else None,
            )
        return None

    def _on_agfs_node_change(self, uri: str, *, subtree: bool = False) -> None:
        index = self._agfs_fts
        if index is not None:
            index.changed(uri, subtree=subtree)

    @_serialize_lazy_initialization("_model_usage_store")
    def _get_model_usage_store(self):
        if self._model_usage_store is None and self._cfg.sql_connection_string:
            from fs.sql_adapter.model_usage_store import SQLModelUsageStore
            self._model_usage_store = SQLModelUsageStore(self._get_shared_sql_pool())
        return self._model_usage_store

    def _bind_model_usage(self, provider):
        tracker = getattr(provider, 'token_tracker', None)
        if tracker is not None:
            tracker.set_usage_store(self._get_model_usage_store())
            if getattr(self._cfg, "billing_enabled", False) and hasattr(tracker, "set_billing_sink"):
                tracker.set_billing_sink(self._record_provider_cost)
        return provider

    def _record_provider_cost(self, payload):
        billing = self._billing_service
        if billing is not None:
            billing.collector.record_provider_call(payload)

    def _uses_sql_billing_ledger(self, backend: str) -> bool:
        from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn

        return backend == "sql" or (
            backend == "auto" and self._use_sql_metadata and self._use_sql and infer_sql_driver_for_dialect_or_dsn(
                self._cfg.sql_dialect, self._cfg.sql_connection_string,
            ).name == "psycopg2"
        )

    @_serialize_lazy_initialization("_billing_service")
    def get_billing_service(self):
        if self._billing_paused or not getattr(self._cfg, "billing_enabled", False):
            return None
        if self._billing_service is not None:
            return self._billing_service

        from billing.calculator import CreditCalculator
        from billing.models import BillingConfig
        from billing.service import BillingService
        from billing.storage_meter import StorageMeteringJob

        config = BillingConfig.from_ogmem_config(self._cfg)
        scan_backend = "agfs"
        if self._use_sql_metadata:
            scan_backend = "sql" if self._use_sql else "hybrid"
        sql_ledger = self._uses_sql_billing_ledger(config.storage_backend)
        sql_pool = self._get_shared_sql_pool() if scan_backend != "agfs" or sql_ledger else None
        agfs_client = self._get_agfs_client() if scan_backend != "sql" or not sql_ledger else None
        if sql_ledger:
            from billing.sql_store import SQLBillingStore

            if sql_pool is None:
                raise ValueError("SQL billing requires an openGauss or PostgreSQL connection")
            store = SQLBillingStore(pool=sql_pool)
        else:
            from billing.agfs_store import AGFSBillingStore

            store = AGFSBillingStore(client=agfs_client, mount_prefix=self._mount_prefix)
            if not store.supports_trace_accounting:
                raise ValueError("AGFS billing requires a LocalFS mount")

        calculator = CreditCalculator(rate_card_path=config.rate_card_path, store=store)

        def vector_count(account):
            return self._get_shared_vector_index().count(filters={"account_id": account})

        meter = StorageMeteringJob(
            store=store, calculator=calculator, backend=scan_backend,
            sql_pool=sql_pool, agfs_client=agfs_client, agfs_mount_prefix=self._mount_prefix,
            vector_count=None if self._agfs_retrieval_enabled else vector_count,
            interval_sec=config.storage_snapshot_interval_sec,
        )
        self._billing_service = BillingService(
            config=config, store=store, calculator=calculator, storage_meter=meter,
            audit_service=self.get_audit_service(),
        )
        if config.storage_snapshot_enabled:
            meter.start()
        return self._billing_service

    def _stop_billing(self, timeout):
        with self._init_lock:
            self._billing_paused = True
            billing = getattr(self, "_billing_service", None)
        if billing is not None:
            if not billing.shutdown(timeout=timeout):
                return False
            with self._init_lock:
                self._billing_service = None
        return True

    def _billing_check_quota(self, ctx: RequestContext | None, meter_key: str):
        return _service_billing_check_quota(self, ctx, meter_key)

    def _evaluate_billing_quota(self, account_id: str, meter_key: str):
        billing = self.get_billing_service()
        if billing is not None:
            return billing.evaluate_quota_for_account(account_id, meter_key)
        return None

    def _billing_record(
        self,
        *,
        meter_key: str,
        stage: str,
        ctx: RequestContext | None,
        input_units: int = 0,
        unit_name: str = "call",
        sub_operation: str = "*",
        idempotency_key: str | None = None,
        metadata: dict | None = None,
    ) -> None:
        _service_billing_record(
            self,
            meter_key=meter_key,
            stage=stage,
            ctx=ctx,
            input_units=input_units,
            unit_name=unit_name,
            sub_operation=sub_operation,
            idempotency_key=idempotency_key,
            metadata=metadata,
        )

    def _sql_runtime_roles(self):
        from contextlib import closing
        from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn

        if not self._cfg.sql_schema_connection_string:
            return ()
        driver = infer_sql_driver_for_dialect_or_dsn(self._cfg.sql_dialect, self._cfg.sql_connection_string)
        if driver.name != "psycopg2":
            return ()
        roles = []
        for dsn in dict.fromkeys(filter(None, (self._cfg.sql_connection_string, self._cfg.sql_worker_connection_string))):
            with closing(driver.connect(dsn, connect_timeout=5)) as conn, conn.cursor() as cur:
                cur.execute("SELECT current_user")
                role, = cur.fetchone()
                roles.append(role)
        return tuple(dict.fromkeys(roles))

    def _get_worker_sql_pool(self):
        if not self._cfg.sql_worker_connection_string:
            return self._get_shared_sql_pool()
        with self._init_lock:
            if self._sql_worker_pool is None:
                from fs.sql_adapter.pool import SharedConnectionPool
                self._sql_worker_pool = SharedConnectionPool(
                    connection_string=self._cfg.sql_worker_connection_string,
                    pool_size=self._cfg.sql_pool_size,
                    dialect=self._cfg.sql_dialect,
                    enforce_db_isolation=self._cfg.tenancy_enforce_db_isolation,
                    schema_pool=self._get_shared_sql_pool(),
                )
            else:
                self._require_configured_sql_ready()
            return self._sql_worker_pool

    def _get_outbox_store(self, fs, *, worker=False):
        """Create the appropriate OutboxStore implementation based on config."""
        if self._use_sql_metadata:
            pool = self._get_worker_sql_pool() if worker else self._get_shared_sql_pool()
            return SQLOutboxStore(
                pool=pool,
                fs=fs,
                per_tenant_cap=self._cfg.outbox_per_tenant_cap,
            )
        if self._select_agfs_backend():
            client = self._get_agfs_client()
            invalidate = self._invalidate_lexical_scopes if self._cfg.retrieval_uses_lexical_projection else None
            return OutboxStore(
                client=client, fs=fs, mount_prefix=self._mount_prefix,
                invalidate_lexical_scopes=invalidate,
            )
        return None

    def _get_worker_outbox_store(self, fs):
        if self._cfg.sql_worker_connection_string:
            return self._get_outbox_store(fs, worker=True)
        return self._get_outbox_store(fs)

    def _invalidate_lexical_scopes(self, scopes) -> None:
        self._get_shared_projection_index().lexical_index.mark_scopes_dirty(scopes)

    def _get_relation_store(self):
        """Create the appropriate RelationStore implementation based on config."""
        if self._use_sql_metadata:
            pool = self._get_shared_sql_pool()
            return SQLRelationStore(pool=pool,
                edge_projection_profile_id=(self._cfg.graph_edge_embedding_profile if self._graph_enabled() else None),
                edge_projection_representation=getattr(
                    self._cfg, "graph_projection_representation", "relation-target-v2",
                ))
        if self._select_agfs_backend():
            client = self._get_agfs_client()
            return AGFSRelationStore(client=client, mount_prefix=self._mount_prefix, fs=self._get_context_fs())
        return None

    @property
    def _agfs_retrieval_enabled(self) -> bool:
        return getattr(self._cfg, "retrieval_mode", "default") == "vector_free"

    def _graph_enabled(self):
        return getattr(self._cfg,"graph_backend","none") == "sql"

    def _graph_profile(self):
        from providers.relation_store.projection_identity import (
            FACTORIZED_REPRESENTATION_VERSION,
            REPRESENTATION_VERSION,
        )
        embedder = self._get_shared_embedder()
        profile = dict(profile_id=self._cfg.graph_edge_embedding_profile,
                    model=getattr(embedder,"model",type(embedder).__name__),
                    dimension=int(getattr(embedder,"dimension",None) or getattr(embedder,"dimensions",None)
                                  or self._cfg.opengauss_dimension),
                    representation_version=getattr(
                        self._cfg, "graph_projection_representation", REPRESENTATION_VERSION,
                    ))
        if profile["representation_version"] == FACTORIZED_REPRESENTATION_VERSION:
            profile.update(max_input_chars=self._cfg.embedding_max_input_chars,
                           multimodal=self._cfg.embedding_multimodal)
        return profile

    @_serialize_lazy_initialization("_graph_component_cache")
    def _get_graph_component_cache(self):
        """Share bounded target and relation components across projection drains."""
        if self._graph_component_cache is None:
            from index.embedding_components import EmbeddingComponentCache
            self._graph_component_cache = EmbeddingComponentCache(max_entries=1024)
        return self._graph_component_cache

    def _graph_projection_components(self):
        if not self._graph_enabled():
            return None,None
        from providers.relation_store.projection_identity import FACTORIZED_REPRESENTATION_VERSION
        from providers.relation_store.sql_projection import SQLEdgeProjectionStore
        profile = self._graph_profile()
        options = {}
        if profile["representation_version"] == FACTORIZED_REPRESENTATION_VERSION:
            options["component_cache"] = self._get_graph_component_cache()
        # Workers own their claim bookkeeping; canonical jobs are shared SQL rows.
        return self._guard_storage(SQLEdgeProjectionStore(pool=self._get_shared_sql_pool(), **options)),profile

    @_serialize_lazy_initialization("_trace_event_store", check_cached_storage=True)
    def _get_trace_event_store(self):
        """Return the lifecycle-trace store for the configured backend."""
        if self._trace_event_store is None and self._use_sql:
            try:
                from fs.sql_adapter.sql_trace_store import SQLTraceEventStore

                self._trace_event_store = SQLTraceEventStore(
                    pool=self._get_shared_sql_pool(),
                    max_turn_events=self._cfg.trace_max_turn_events,
                )
                self._trace_store_unsupported_error = None
            except _StorageUnavailable:
                raise
            except ValueError as exc:
                self._trace_store_unsupported_error = str(exc)
                logger.warning("SQLTraceEventStore unsupported dialect: %s", exc)
                return None
            except Exception as exc:
                logger.warning("SQLTraceEventStore initialization failed: %s", exc)
                return None
        elif self._trace_event_store is None:
            self._require_configured_sql_ready()
            if not _HAS_AGFS:
                return None
            try:
                self._trace_event_store = AGFSTraceEventStore(
                    client=self._get_agfs_client(),
                    mount_prefix=self._mount_prefix,
                    max_turn_events=self._cfg.trace_max_turn_events,
                )
            except Exception as exc:
                logger.warning("AGFSTraceEventStore initialization failed: %s", exc)
                return None
        return self._trace_event_store

    def _get_skill_sedimentation_service(self):
        if not self._cfg.skill_sedimentation_enabled:
            return None
        if self._skill_sedimentation_service is None:
            from skills.sedimentation import SedimentationSettings, SkillSedimentationService

            trace_store = self._get_trace_event_store()
            context_fs = self._get_context_fs()
            if trace_store is None or context_fs is None:
                raise RuntimeError("skill sedimentation stores are unavailable")
            assessor_cfg = replace(self._provider_cfg, llm_temperature=0.0)
            reviewer_cfg = replace(
                self._provider_cfg,
                provider=self._cfg.skill_reviewer_provider or self._provider_cfg.provider,
                openai_llm_model=(
                    self._cfg.skill_reviewer_model or self._provider_cfg.openai_llm_model
                ),
                llm_temperature=0.0,
            )
            try:
                embedder = self._get_shared_embedder()
            except Exception as exc:
                raise RuntimeError(
                    "skill sedimentation requires semantic embeddings for safe deduplication"
                ) from exc
            self._skill_sedimentation_service = SkillSedimentationService(
                trace_store=trace_store,
                context_fs=context_fs,
                assessor_llm=self._bind_model_usage(assessor_cfg.create_llm()),
                reviewer_llm=self._bind_model_usage(reviewer_cfg.create_llm()),
                settings=SedimentationSettings.from_config(self._cfg),
                embedder=embedder,
                get_billing_service=self.get_billing_service,
            )
        return self._skill_sedimentation_service

    def _start_skill_sedimentation_worker(self) -> None:
        if self._skill_sedimentation_thread is not None:
            if self._skill_sedimentation_thread.is_alive():
                return
            self._skill_sedimentation_thread = None
            self._skill_sedimentation_worker = None
        from skills.sedimentation import SkillSedimentationWorker

        skill_service = self._get_skill_sedimentation_service()
        if skill_service is None:
            return
        if self._admission is not None and not getattr(skill_service, "_migration_batch_guarded", False):
            skill_service.process_batch = self._admission.wrap(skill_service.process_batch, write=True)
            skill_service._migration_batch_guarded = True
        self._skill_sedimentation_worker = SkillSedimentationWorker(
            skill_service,
            self._skill_account_ids,
            interval_seconds=self._cfg.skill_scan_interval_seconds,
            worker_id=f"skill-{uuid4().hex[:16]}",
            batch_size=self._cfg.skill_batch_size,
            account_workers=self._cfg.skill_account_workers,
        )
        self._skill_sedimentation_thread = threading.Thread(
            target=self._skill_sedimentation_worker.run,
            daemon=True,
            name="ogmemory-skill-sedimentation",
        )
        self._skill_sedimentation_thread.start()

    def _skill_account_scope(self):
        from core.tenant_selection import TenantSelection

        selection = TenantSelection.from_environment()
        accounts = self.get_key_manager().get_accounts() if self._cfg.role_control_enabled else ()
        inactive = {row["account_id"] for row in accounts if row.get("status", "active") != "active"}
        if selection.mode == "allow":
            return {"account_ids": [account for account in selection.accounts if account not in inactive]}
        if selection.mode == "deny":
            inactive.update(selection.accounts)
        return {"excluded_account_ids": tuple(sorted(inactive))} if inactive else {}

    def _skill_account_ids(self) -> list[str]:
        try:
            trace_store = self._get_trace_event_store()
            if trace_store is None:
                return []
            return trace_store.list_pending_skill_accounts(
                **({"account_ids": None} | self._skill_account_scope()),
                limit=max(1, self._cfg.skill_account_workers * 2),
            )
        except Exception:
            logger.warning("Unable to discover accounts with pending skill work", exc_info=True)
            raise

    def wake_skill_sedimentation(self) -> None:
        """Wake the asynchronous worker; never run generation on the request thread."""

        if self._skill_sedimentation_worker is not None:
            self._skill_sedimentation_worker.wake()

    def stop_skill_sedimentation(self, timeout: float = 5.0) -> bool:
        if self._skill_sedimentation_worker is not None:
            self._skill_sedimentation_worker.stop()
        if self._skill_sedimentation_thread is not None:
            self._skill_sedimentation_thread.join(timeout=timeout)
            if self._skill_sedimentation_thread.is_alive():
                logger.warning("Skill sedimentation worker did not stop within %.1fs", timeout)
                return False
        self._skill_sedimentation_worker = None
        self._skill_sedimentation_thread = None
        return True

    def list_skill_candidates(
        self,
        ctx: RequestContext,
        *,
        state: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        if not ctx.agent_id:
            raise ValueError("agent_id is required to list skill candidates")
        store = self._get_trace_event_store()
        if store is None:
            raise RuntimeError("trace store unavailable")
        return store.list_skill_candidates(
            account_id=ctx.account_id,
            agent_id=ctx.agent_id,
            state=state,
            limit=limit,
        )

    def list_published_skills(
        self,
        ctx: RequestContext,
        *,
        limit: int = 50,
        cursor: str | None = None,
        source: str | None = None,
    ) -> dict:
        """Return one stable page from generated and managed Skill stores."""

        from skills.artifact import is_governed_skill, is_managed_skill, validate_skill_name
        from skills.management import validate_managed_skill_name

        if not ctx.agent_id:
            raise ValueError("agent_id is required to list skills")
        if limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        if source not in {None, "generated", "imported"}:
            raise ValueError("source must be generated or imported")
        cursor_name = None
        cursor_source = None
        if cursor:
            if "|" in cursor:
                cursor_name, cursor_source = cursor.rsplit("|", 1)
                if cursor_source == "imported":
                    validate_managed_skill_name(cursor_name)
                elif cursor_source == "generated":
                    validate_skill_name(cursor_name)
                else:
                    raise ValueError("invalid skill cursor")
            else:
                cursor_name, cursor_source = validate_skill_name(cursor), "generated"
        context_fs = self._get_context_fs()
        rows: list[dict] = []
        seen_keys: set[tuple[str, str]] = set()
        roots = (
            (
                "generated",
                f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/skills/generated",
                is_governed_skill,
            ),
            (
                "imported",
                f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/skills/imported",
                is_managed_skill,
            ),
            (
                "generated",
                f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/skills",
                is_governed_skill,
            ),
        )
        for row_source, base_uri, published in roots:
            if source and row_source != source:
                continue
            root_rows: list[dict] = []
            target = limit + 1

            def append_node(node) -> None:
                if not published(node) or len(root_rows) >= target:
                    return
                name = node.uri.rsplit("/", 1)[-1]
                row_key = (name, row_source)
                if row_key in seen_keys or (
                    cursor_name and row_key <= (cursor_name, cursor_source)
                ):
                    return
                seen_keys.add(row_key)
                root_rows.append({
                    "name": name,
                    "description": node.metadata.get(
                        "package_description", node.abstract
                    ),
                    "source": row_source,
                    "updated_at": node.metadata.get("updated_at", ""),
                })

            after_uri = f"{base_uri}/{cursor_name}" if cursor_name else None
            if cursor_name and row_source == "imported" and cursor_source == "generated":
                same_name_uri = f"{base_uri}/{cursor_name}"
                if context_fs.exists(same_name_uri, ctx):
                    append_node(context_fs.read_node(same_name_uri, ctx))

            if hasattr(context_fs, "list_node_summaries_page"):
                while len(root_rows) < target:
                    batch_size = target - len(root_rows)
                    nodes = context_fs.list_node_summaries_page(
                        base_uri, ctx, limit=batch_size, after_uri=after_uri,
                    )
                    if not nodes:
                        break
                    for node in nodes:
                        append_node(node)
                    after_uri = nodes[-1].uri
                    if len(nodes) < batch_size:
                        break
            else:
                uris = sorted(context_fs.list_children(base_uri, ctx))
                for uri in uris:
                    if after_uri and uri <= after_uri:
                        continue
                    append_node(context_fs.read_node(uri, ctx))
                    if len(root_rows) >= target:
                        break
            rows.extend(root_rows)
        rows.sort(key=lambda row: (row["name"], row["source"]))
        page = rows[:limit]
        truncated = len(rows) > limit
        payload = {"skills": page, "truncated": truncated}
        if truncated and page:
            payload["next_cursor"] = f"{page[-1]['name']}|{page[-1]['source']}"
        return payload

    @property
    def default_agent_id(self) -> str:
        return self._cfg.agent_id

    @property
    def skill_search_scan_limit(self) -> int:
        return int(self._cfg.skill_search_scan_limit)

    def read_published_skill(
        self, ctx: RequestContext, name: str, source: str | None = None
    ):
        """Read one published Skill selected by name and optional source."""

        from core.errors import NodeNotFoundError
        from skills.artifact import (
            internal_managed_skill_uri,
            internal_skill_uri,
            is_governed_skill,
            is_managed_skill,
            legacy_internal_skill_uri,
        )

        if source not in {None, "generated", "imported"}:
            raise ValueError("source must be generated or imported")
        candidates = []
        if source in {None, "generated"}:
            try:
                generated_uris = (
                    internal_skill_uri(ctx.account_id, ctx.agent_id, name),
                    legacy_internal_skill_uri(ctx.account_id, ctx.agent_id, name),
                )
                candidates.extend(
                    ("generated", uri, is_governed_skill) for uri in generated_uris
                )
            except ValueError:
                if source == "generated":
                    raise
        if source in {None, "imported"}:
            candidates.append((
                "imported",
                internal_managed_skill_uri(ctx.account_id, ctx.agent_id, name),
                is_managed_skill,
            ))
        found = []
        found_sources = set()
        context_fs = self._get_context_fs()
        for candidate_source, uri, published in candidates:
            try:
                node = context_fs.read_node(uri, ctx)
            except (FileNotFoundError, NodeNotFoundError):
                continue
            if published(node) and candidate_source not in found_sources:
                if candidate_source == "imported":
                    node.content = node.metadata.get("package_skill_md", node.content)
                    node.abstract = node.metadata.get("package_description", node.abstract)
                found.append(node)
                found_sources.add(candidate_source)
        if not found:
            raise FileNotFoundError("published skill not found")
        if len(found) > 1:
            raise ValueError("skill name is ambiguous; source is required")
        return found[0]

    def validate_managed_skill(
        self,
        data,
        *,
        expected_name: str | None = None,
        strict: bool = False,
        skill_dir_name: str | None = None,
        source_path: str | None = None,
    ) -> dict:
        """Validate supported skill input without writing it."""

        from skills.management import (
            package_file_manifest,
            parse_managed_skill,
            validate_skill_format,
        )

        result = validate_skill_format(
            data,
            strict=strict,
            skill_dir_name=skill_dir_name,
            source_path=source_path,
        )
        if expected_name is not None and result.get("name") != expected_name:
            raise ValueError("skill content name must match the requested name")
        if not result["valid"]:
            return result
        try:
            skill = parse_managed_skill(data)
        except ValueError as exc:
            result["valid"] = False
            result["errors"].append({
                "rule": "installable",
                "message": str(exc),
                "field": "data",
            })
            return result
        result.update({
            "content_bytes": len(skill.content.encode("utf-8")),
            "package_bytes": skill.total_bytes,
            "auxiliary_files": skill.auxiliary_files,
            "files": package_file_manifest(skill, source="imported"),
        })
        return result

    def add_managed_skill(
        self,
        ctx: RequestContext,
        data=None,
        *,
        archive_base64: str | None = None,
        path: str | None = None,
    ) -> dict:
        """Install one explicit complete Skill package."""

        from core.errors import ConcurrentModificationError
        from skills.artifact import artifact_body_hash, internal_managed_skill_uri
        from skills.management import parse_managed_skill

        self._require_skill_management_role(ctx)
        data = self._managed_skill_input(data, archive_base64, path)
        skill = parse_managed_skill(data)
        uri = internal_managed_skill_uri(ctx.account_id, ctx.agent_id, skill.name)
        fs = self._require_skill_fs()
        now = _dt.now(UTC).isoformat()
        node = ContextNode(
            uri=uri,
            context_type="SKILL",
            category="skill",
            level=0,
            owner_space=ctx.agent_space_name(),
            abstract=skill.description[:200],
            overview=f"Agent skill: {skill.name}",
            content=skill.content,
            metadata={
                "ogmemory_managed": True,
                "publication_status": "published",
                "content_hash": artifact_body_hash(skill.content),
                "package_skill_md": skill.content,
                "package_description": skill.description,
                "package_files": skill.serialized_files(),
                "package_bytes": skill.total_bytes,
                "created_at": now,
                "updated_at": now,
                "_expected_version": 0,
            },
        )
        try:
            fs.write_node(node, ctx)
        except ConcurrentModificationError as exc:
            raise FileExistsError(f"skill already exists: {skill.name}") from exc
        return self._managed_skill_result(node, action="create", version=1)

    def update_managed_skill(
        self,
        ctx: RequestContext,
        name: str,
        data=None,
        *,
        archive_base64: str | None = None,
        path: str | None = None,
    ) -> dict:
        """Replace one imported Skill package without touching generated skills."""

        from skills.artifact import artifact_body_hash
        from skills.management import parse_managed_skill, validate_managed_skill_name

        self._require_skill_management_role(ctx)
        data = self._managed_skill_input(data, archive_base64, path)
        name = validate_managed_skill_name(name)
        skill = parse_managed_skill(data)
        if skill.name != name:
            raise ValueError("skill content name must match the requested name")

        existing = self.read_published_skill(ctx, name, source="imported")
        version = existing.metadata.get("version")
        if not isinstance(version, int) or version < 1:
            raise ValueError("imported skill has an invalid version")

        now = _dt.now(UTC).isoformat()
        node = ContextNode(
            uri=existing.uri,
            context_type="SKILL",
            category="skill",
            level=0,
            owner_space=ctx.agent_space_name(),
            abstract=skill.description[:200],
            overview=f"Agent skill: {skill.name}",
            content=skill.content,
            metadata={
                "ogmemory_managed": True,
                "publication_status": "published",
                "content_hash": artifact_body_hash(skill.content),
                "package_skill_md": skill.content,
                "package_description": skill.description,
                "package_files": skill.serialized_files(),
                "package_bytes": skill.total_bytes,
                "created_at": existing.metadata.get("created_at", now),
                "updated_at": now,
                "_expected_version": version,
            },
        )
        self._require_skill_fs().write_node(node, ctx)
        return self._managed_skill_result(
            node, action="update", version=version + 1
        )

    def delete_published_skill(
        self, ctx: RequestContext, name: str, source: str | None
    ) -> dict:
        """Delete one published Skill from the selected source."""

        from core.errors import NodeNotFoundError
        from skills.artifact import (
            canonical_skill_uri,
            internal_skill_uri,
            is_governed_skill,
            legacy_internal_skill_uri,
        )

        if source not in {"generated", "imported"}:
            raise ValueError("source is required and must be generated or imported")
        self._require_skill_management_role(ctx)
        _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_DELETE)
        node = self.read_published_skill(ctx, name, source=source)
        fs = self._require_skill_fs()
        nodes = [node]
        if source == "generated":
            for uri in (
                internal_skill_uri(ctx.account_id, ctx.agent_id, name),
                legacy_internal_skill_uri(ctx.account_id, ctx.agent_id, name),
            ):
                if uri == node.uri:
                    continue
                try:
                    candidate = fs.read_node(uri, ctx)
                except (FileNotFoundError, NodeNotFoundError):
                    continue
                if is_governed_skill(candidate):
                    nodes.append(candidate)

        deleted = False
        for candidate in nodes:
            try:
                fs.delete_node(candidate.uri, ctx)
                deleted = True
            except (FileNotFoundError, NodeNotFoundError):
                continue
        if not deleted:
            raise FileNotFoundError("published skill not found")
        _service_billing_record(
            self,
            meter_key=MeterKey.OP_MEMORY_DELETE,
            stage="skill_delete",
            ctx=ctx,
            input_units=1,
            unit_name="call",
            metadata={"skill_name": name, "source": source},
        )
        return {
            "name": name,
            "uri": canonical_skill_uri(name, source),
            "source": source,
            "action": "delete",
        }

    def read_managed_skill_file(
        self, ctx: RequestContext, name: str, path: str
    ) -> dict:
        """Read one sanitized file from an installed managed Skill package."""

        import base64

        from skills.management import (
            PackageFile,
            deserialize_package_file,
            package_file_uri,
        )

        node = self.read_published_skill(ctx, name, source="imported")
        if path == "SKILL.md":
            item = PackageFile("SKILL.md", node.content.encode("utf-8"), "text/markdown")
        else:
            item = None
            for record in node.metadata.get("package_files") or []:
                candidate = deserialize_package_file(record)
                if candidate.path == path:
                    item = candidate
                    break
            if item is None:
                raise FileNotFoundError(f"skill package file not found: {path}")
        result = {
            "name": item.path.rsplit("/", 1)[-1],
            "path": item.path,
            "uri": package_file_uri(name, item.path),
            "source": "imported",
            "media_type": item.media_type,
            "size": len(item.data),
            "sha256": item.sha256,
        }
        if b"\x00" not in item.data:
            try:
                result["content"] = item.data.decode("utf-8")
                result["encoding"] = "utf-8"
                return result
            except UnicodeDecodeError:
                pass
        result["content_base64"] = base64.b64encode(item.data).decode("ascii")
        result["encoding"] = "base64"
        return result

    def _require_skill_fs(self):
        fs = self._get_context_fs()
        if fs is None:
            raise RuntimeError("ContextFS unavailable for skill management")
        return fs

    def _require_skill_management_role(self, ctx: RequestContext) -> None:
        if not ctx.agent_id:
            raise ValueError("agent_id is required to manage skills")
        self.get_auth_service().require_role(ctx, Role.ADMIN, Role.ROOT)

    @staticmethod
    def _managed_skill_input(data, archive_base64: str | None, path: str | None):
        sources = sum(value is not None for value in (data, archive_base64, path))
        if sources != 1:
            raise ValueError("exactly one of data, archive_base64, or path is required")
        if archive_base64 is not None:
            from skills.management import decode_skill_archive_base64

            return decode_skill_archive_base64(archive_base64)
        if path is not None:
            from skills.management import load_managed_skill_path

            return load_managed_skill_path(path)
        return data

    @staticmethod
    def _managed_skill_result(node: ContextNode, *, action: str, version: int) -> dict:
        name = node.uri.rsplit("/", 1)[-1]
        uri = f"ogmemory://skills/imported/{name}"
        return {
            "status": "success",
            "name": name,
            "description": node.metadata.get("package_description", node.abstract),
            "root_uri": uri,
            "uri": uri,
            "source": "imported",
            "action": action,
            "version": version,
            "auxiliary_files": len(node.metadata.get("package_files") or []),
            "package_bytes": node.metadata.get(
                "package_bytes", len(node.content.encode("utf-8"))
            ),
        }

    def _fast_extraction_enabled(self) -> bool:
        config = getattr(self, "_cfg", None)
        return (getattr(config, "extraction_engine", "llm") == "llm"
                and getattr(config, "extraction_mode", None) == "fast")

    def _get_chunker(self, *, fast=None) -> ConversationChunker | None:
        """Create a ConversationChunker if chunking is enabled.

        Returns None if chunking is disabled or not configured.
        """
        if not getattr(self._cfg, "chunking_enabled", False):
            return None

        if fast is None:
            fast = self._fast_extraction_enabled()
        return ConversationChunker(
            llm=None if fast else self.get_llm(),
            max_tokens=getattr(self._cfg, "chunk_max_segment_tokens", 8000),
            max_messages=getattr(self._cfg, "chunk_max_messages", 500),
            min_chunk_tokens=getattr(self._cfg, "chunk_min_tokens", 300),
            use_llm_boundary=getattr(self._cfg, "chunk_llm_boundary", True),
        )

    @staticmethod
    def _session_summary_source(messages):
        lines, participants = [], set()
        for msg in messages:
            role = msg.get("role", "unknown") if isinstance(msg, dict) else getattr(msg, "role", "unknown")
            content = msg.get("content", "") if isinstance(msg, dict) else getattr(msg, "content", "")
            if isinstance(content, list):
                content = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("text"))
            if content:
                lines.append(f"{role}: {content}")
                if role not in ("system", "assistant"):
                    participants.add(role)
        return "\n".join(lines), ", ".join(sorted(participants))

    @staticmethod
    def _generate_summary_candidate(messages, session_time, session_id, llm):
        """Generate the summary candidate from a frozen source snapshot."""
        from extraction.summary_generator import SessionSummaryGenerator

        check_deadline()
        messages_text, participants = MemoryService._session_summary_source(messages)
        if not messages_text.strip():
            return None
        generator = SessionSummaryGenerator(llm=llm)
        summary = generator.generate(messages_text, session_time, participants)
        check_deadline()
        if summary:
            formatted = generator.format_summary(summary)
            if not formatted.strip():
                logger.info("Skipping blank L0 summary: session=%s", session_id[:8])
                return None
            return generator.build_candidate(
                summary, formatted, session_time, participants, session_id,
            )
        return None

    @staticmethod
    def _summary_stage_inputs(messages, session_time, session_id, llm):
        from core.model_stage import model_signature
        from extraction.summary_generator import SUMMARY_PROMPT, SUMMARY_SCHEMA

        return {"messages": deepcopy(messages), "session_id": session_id,
                "session_time": session_time.isoformat() if session_time else None,
                "prompt": SUMMARY_PROMPT, "schema": SUMMARY_SCHEMA,
                "model": model_signature(llm), "version": 1}

    @contextmanager
    def _parallel_session_summary(self, messages, session_time, ctx, session_id, write_api,
                                  candidate_checkpoint=None, publication_scope=None, candidate_future=None):
        """Join summary generation at the owner-thread write boundary."""
        from core.model_stage import stage_collector_scope, wait_model_result

        restored = candidate_checkpoint.load() if candidate_checkpoint is not None else None
        if restored is not None:
            self._generate_and_write_summary(messages, session_time, ctx, session_id, write_api,
                                             candidate_checkpoint=candidate_checkpoint,
                                              accepted_candidates=restored[0],
                                              publication_scope=publication_scope)
            yield lambda: None
            return
        fast = (candidate_checkpoint.journal.fast_extraction if candidate_checkpoint is not None
                else getattr(write_api, "_fast_extraction", False))
        if fast is True:
            yield None
            return
        llm = self.get_llm()
        inputs = (self._summary_stage_inputs(messages, session_time, session_id, llm)
                  if candidate_checkpoint is not None else None)
        cached = (candidate_checkpoint.load_stage("session_summary", inputs)
                  if candidate_checkpoint is not None else None)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-summary") as pool:
            if cached is not None:
                future = Future()
                future.set_result(CandidateMemory(**cached["candidate"]) if cached["candidate"] else None)
            elif candidate_future is not None:
                future = candidate_future
            else:
                future = pool.submit(copy_context().run, self._generate_summary_candidate,
                                     deepcopy(messages), session_time, session_id, llm)
            written, saved = False, cached is not None or candidate_future is not None

            def collect():
                nonlocal saved
                if (candidate_checkpoint is not None and not saved and future.done()
                        and future.exception() is None):
                    candidate = future.result()
                    candidate_checkpoint.save_stage("session_summary", inputs,
                        {"candidate": asdict(candidate) if candidate is not None else None})
                    saved = True

            def before_write():
                nonlocal written
                if not written:
                    self._generate_and_write_summary(
                        messages, session_time, ctx, session_id, write_api,
                        candidate_checkpoint=candidate_checkpoint, candidate_future=future,
                        publication_scope=publication_scope,
                    )
                    written = True

            with stage_collector_scope(collect):
                try:
                    yield before_write
                    before_write()
                finally:
                    try:
                        wait_model_result(future)
                    except Exception:
                        if not future.done() or future.exception() is None:
                            raise
                    else:
                        collect()

    def _generate_and_write_summary(
        self,
        messages: list[dict],
        session_time,
        ctx,
        session_id: str,
        write_api,
        candidate_checkpoint=None,
        candidate_future=None,
        accepted_candidates=None,
        publication_scope=None,
    ) -> None:
        """Generate L0 structured summary for a session and write to storage."""
        from core.model_stage import wait_model_result

        check_deadline()
        try:
            if accepted_candidates is None and candidate_checkpoint is not None:
                restored = candidate_checkpoint.load()
                accepted_candidates = restored[0] if restored is not None else None
            candidate = None
            if accepted_candidates is None:
                candidate = (wait_model_result(candidate_future) if candidate_future is not None else
                             self._generate_summary_candidate(messages, session_time, session_id, self.get_llm()))
                check_deadline()
            with (publication_scope or nullcontext)():
                if candidate_checkpoint is not None:
                    if accepted_candidates is None:
                        accepted_candidates = candidate_checkpoint.accept([candidate] if candidate else [],
                                                                           int(candidate is not None), 0)
                    plans = write_api._write_checkpointed_candidates(accepted_candidates, ctx, candidate_checkpoint)
                    if accepted_candidates and not plans:
                        raise RuntimeError("summary rejected before writing")
                elif candidate is not None:
                    write_api.write_memory(candidate, ctx)
            if candidate is None:
                return
            logger.info(
                "L0 summary written: session=%s len=%d",
                session_id[:8], len(candidate.content),
            )
        except OperationDeadlineExceededError:
            raise
        except Exception as exc:
            if candidate_checkpoint is not None:
                raise
            logger.warning("L0 summary generation failed: %s", exc, exc_info=True)

    def _chunk_and_extract(
        self,
        messages: list[dict],
        write_api,
        ctx,
        session_time,
        session_summary: str,
        tool_stats_text: str,
        extraction_run_id: str,
        session_id: str,
        archive_id: str | None = None,
        extraction_journal=None,
    ) -> dict:
        """Extract memories from messages, optionally chunking first.

        When chunking is enabled, splits messages into chunks via
        ConversationChunker and calls write_api.commit_session() for each
        chunk independently.  Aggregates results from all chunks.

        When chunking is disabled (or produces a single chunk), falls back
        to a single commit_session() call — identical to the original path.
        """
        from fs.sql_adapter.session_mutation import active_session_guard
        check_deadline()
        guard = active_session_guard()
        if guard is not None:
            guard.ensure_owned()
        if isinstance(extraction_journal, LifecycleBatchJournal):
            return self._extract_lifecycle_source(write_api, ctx, session_id, extraction_journal)
        if extraction_journal is not None:
            return self._chunk_and_extract_recoverable(write_api, ctx, session_id, extraction_journal)
        with self._parallel_session_summary(messages, session_time, ctx, session_id, write_api) as before_write:
            return self._commit_session_chunks(messages, write_api, ctx, session_time, session_summary,
                                               tool_stats_text, extraction_run_id, session_id, archive_id,
                                               before_write)

    def _commit_session_chunks(self, messages, write_api, ctx, session_time, session_summary,
                               tool_stats_text, extraction_run_id, session_id, archive_id, before_write):
        chunker = self._get_chunker()

        if chunker is None:
            result = write_api.commit_session(
                messages=messages,
                ctx=ctx,
                confidence_threshold=0.5,
                wait=True,
                session_time=session_time,
                session_summary=session_summary,
                tool_stats_text=tool_stats_text,
                archive_id=archive_id,
                before_write=before_write,
            )
            # Store raw chunk text for retrieval fallback
            try:
                write_api.write_raw_chunk(
                    messages=messages, ctx=ctx, chunk_index=0,
                    session_id=session_id, session_time=session_time,
                )
            except Exception as exc:
                logger.debug("raw chunk write failed (no-chunker): %s", exc)
            return result

        chunking_result = chunker.chunk_messages(messages, flush=True)

        if not chunking_result.chunks:
            logger.info(
                "chunk_and_extract: chunker returned no chunks, run=%s session=%s",
                extraction_run_id, session_id[:8],
            )
            return {
                "candidates_extracted": 0,
                "candidates_filtered": 0,
                "writes_completed": 0,
                "writes_skipped": 0,
                "writes_failed": 0,
                "plans": [],
            }

        if len(chunking_result.chunks) == 1:
            # Single chunk — no need for multi-extract overhead
            logger.info(
                "chunk_and_extract: single chunk, run=%s session=%s msgs=%d",
                extraction_run_id, session_id[:8], len(chunking_result.chunks[0]),
            )
            result = write_api.commit_session(
                messages=chunking_result.chunks[0],
                ctx=ctx,
                confidence_threshold=0.5,
                wait=True,
                session_time=session_time,
                session_summary=session_summary,
                tool_stats_text=tool_stats_text,
                archive_id=archive_id,
                before_write=before_write,
            )
            # Store raw chunk text for retrieval fallback
            try:
                write_api.write_raw_chunk(
                    messages=chunking_result.chunks[0], ctx=ctx, chunk_index=0,
                    session_id=session_id, session_time=session_time,
                )
            except Exception as exc:
                logger.debug("raw chunk write failed (single chunk): %s", exc)
            return result

        # Multi-chunk extraction: each chunk gets its own commit_session()
        logger.info(
            "chunk_and_extract: multi-chunk extraction, run=%s session=%s "
            "chunks=%d total_msgs=%d",
            extraction_run_id, session_id[:8],
            len(chunking_result.chunks), len(messages),
        )

        aggregated = {
            "candidates_extracted": 0,
            "candidates_filtered": 0,
            "writes_completed": 0,
            "writes_skipped": 0,
            "writes_failed": 0,
            "plans": [],
        }
        non_fast_degraded = False

        for idx, chunk in enumerate(chunking_result.chunks):
            check_deadline()
            logger.info(
                "chunk_and_extract: processing chunk %d/%d, run=%s session=%s msgs=%d",
                idx + 1, len(chunking_result.chunks),
                extraction_run_id, session_id[:8], len(chunk),
            )
            try:
                chunk_result = write_api.commit_session(
                    messages=chunk,
                    ctx=ctx,
                    confidence_threshold=0.5,
                    wait=True,
                    session_time=session_time,
                    session_summary=session_summary,
                    tool_stats_text=tool_stats_text,
                    archive_id=archive_id,
                    before_write=before_write,
                )
                for key in (
                    "candidates_extracted",
                    "candidates_filtered",
                    "writes_completed",
                    "writes_skipped",
                    "writes_failed",
                ):
                    aggregated[key] += chunk_result.get(key, 0)
                aggregated["plans"].extend(chunk_result.get("plans", []))
                if chunk_result.get("degraded"):
                    aggregated.update(degraded=True, recovery_mode="partial", reason=chunk_result["reason"])
                    if chunk_result.get("fast_partial") and not non_fast_degraded:
                        aggregated["fast_partial"] = True
                    else:
                        non_fast_degraded = True
                        aggregated.pop("fast_partial", None)
                    aggregated.setdefault("failed_nodes", []).extend(
                        {"slot": f"chunk:{idx}", **failure} for failure in chunk_result.get("failed_nodes", []))
                if chunk_result.get("deferred_items"):
                    aggregated.setdefault("deferred_items", []).extend(
                        {"slot": f"chunk:{idx}", **item} for item in chunk_result.get("deferred_items", []))
                # Store raw chunk text for retrieval fallback
                try:
                    write_api.write_raw_chunk(
                        messages=chunk, ctx=ctx, chunk_index=idx,
                        session_id=session_id, session_time=session_time,
                    )
                except Exception as raw_exc:
                    logger.debug("raw chunk write failed (chunk %d): %s", idx, raw_exc)
            except OperationDeadlineExceededError:
                raise
            except Exception as exc:
                logger.warning(
                    "chunk_and_extract: chunk %d/%d failed, run=%s session=%s: %s",
                    idx + 1, len(chunking_result.chunks),
                    extraction_run_id, session_id[:8], exc,
                )
                aggregated["writes_failed"] += 1

        logger.info(
            "chunk_and_extract: all chunks done, run=%s session=%s "
            "chunks=%d extracted=%d writes=%d failed=%d",
            extraction_run_id, session_id[:8],
            len(chunking_result.chunks),
            aggregated["candidates_extracted"],
            aggregated["writes_completed"],
            aggregated["writes_failed"],
        )
        return aggregated

    def _new_extraction_config(self, buffer=None):
        if buffer is not None:
            pending = buffer.runtime_extensions.get(EXTENSION_KEY, {}).get("batch")
            if pending is not None:
                return frozen_extraction_config(pending)
        from service.api import MemoryWriteAPI
        from service.deterministic_ingest import extraction_configuration
        api = self.get_write_api()
        return extraction_configuration(api) if isinstance(api, MemoryWriteAPI) else {"engine": "llm"}

    def _extract_lifecycle_source(self, write_api, ctx, session_id, journal):
        while True:
            lifecycle = journal.batch["lifecycle"]
            reason = lifecycle.get("source_only_reason")
            if reason:
                with source_only_recovery(ctx, journal.batch["archive_id"], reason):
                    return self._chunk_and_extract_recoverable(write_api, ctx, session_id, journal)
            try:
                return self._chunk_and_extract_recoverable(write_api, ctx, session_id, journal)
            except (LLMTransientError, OperationDeadlineExceededError):
                raise
            except ExtractionIncompleteError as exc:
                failures = lifecycle.get("extraction_failures", 0) + 1
                detail = error_fields(exc, journal.batch["client_request_id"])["error_detail"]
                update = {"extraction_failures": failures, "extraction_error_detail": detail}
                if failures > MAX_ATTEMPTS:
                    update["source_only_reason"] = str(exc)[:1000] or type(exc).__name__
                journal.mutate(lambda batch: batch["lifecycle"].update(update))
                logger.warning("Lifecycle extraction recovery session=%s archive=%s attempt=%d error=%s",
                               session_id, journal.batch["archive_id"], failures, exc)

    def _chunk_and_extract_recoverable(self, write_api, ctx, session_id, journal, *, publication_scope=None,
                                       summary_future=None):
        write_api = self._write_api_for_journal(write_api, journal)
        batch = journal.batch
        messages = batch["messages"]
        session_time = _parse_session_time(batch.get("session_time"))
        reason = source_only_reason()

        def make_chunks():
            if journal.extraction_engine == "deterministic":
                return [messages]
            fast = bool(reason) or journal.fast_extraction
            if fast == self._fast_extraction_enabled():
                chunker = self._get_chunker()
            else:
                chunker = self._get_chunker(fast=fast)
            return chunker.chunk_messages(messages, flush=True).chunks if chunker else [messages]

        chunks = journal.chunks(make_chunks)
        for index, chunk in enumerate(chunks):
            with (publication_scope or nullcontext)():
                write_api.write_raw_chunk(messages=chunk, ctx=ctx, chunk_index=index,
                                         session_id=session_id, session_time=session_time,
                                         candidate_checkpoint=journal.checkpoint(f"raw:{index}"))
        aggregated = {"candidates_extracted": 0, "candidates_filtered": 0,
                      "writes_completed": 0, "writes_skipped": 0, "writes_failed": 0, "plans": []}
        if reason:
            stored_candidates, stored_plans = [], []
            for slot in list(journal.batch["slots"]):
                if slot.startswith("raw:"):
                    continue
                checkpoint = journal.checkpoint(slot)
                candidates, extracted, filtered = checkpoint.load()
                with (publication_scope or nullcontext)():
                    plans = write_api._write_checkpointed_candidates(candidates, ctx, checkpoint, source_only=True)
                if slot == "summary":
                    continue
                stored_candidates.extend(candidates)
                stored_plans.extend(plans)
                aggregated["candidates_extracted"] += extracted
                aggregated["candidates_filtered"] += filtered
                aggregated["writes_completed"] += sum(plan.action != "skip" for plan in plans)
                aggregated["writes_skipped"] += sum(plan.action == "skip" for plan in plans)
                aggregated["plans"].extend({"action": plan.action, "target_uri": plan.target_uri,
                                             "merged_fields": plan.merged_fields} for plan in plans)
            logger.warning("Extraction completed from preserved source session=%s archive=%s reason=%s",
                           session_id, batch["archive_id"], reason)
            failures = journal.unresolved_node_failures()
            with (publication_scope or nullcontext)():
                graph = write_api.finish_partial_relations(stored_candidates, stored_plans, ctx,
                                                          checkpoint=journal.checkpoint("chunk:0"))
            return {**aggregated, "degraded": True,
                    "recovery_mode": "partial" if aggregated["writes_completed"] else "source_only",
                    "failed_nodes": failures, "graph": graph,
                    "reason": reason}
        from extraction.node_processing import NodeProcessingPartialError
        from service.api import MemoryWriteAPI, accumulate_commit_writes

        failures = []
        non_fast_degraded = False

        def semantic_chunks():
            for index, chunk in enumerate(chunks):
                slot = f"chunk:{index}"
                if journal.fast_extraction and isinstance(write_api, MemoryWriteAPI):
                    yield from write_api.fast_source_parts(chunk, journal.checkpoint(slot), session_time,
                                                           batch["session_summary"], batch["tool_stats_text"])
                else:
                    yield slot, chunk, None

        with self._parallel_session_summary(messages, session_time, ctx, session_id, write_api,
                                            journal.checkpoint("summary"),
                                            publication_scope, candidate_future=summary_future) as before_write:
            for slot, chunk, source_part in semantic_chunks():
                check_deadline()
                try:
                    result = write_api.commit_session(
                        messages=chunk, ctx=ctx, confidence_threshold=.5, wait=True,
                        session_time=session_time, session_summary=batch["session_summary"],
                        tool_stats_text=batch["tool_stats_text"], archive_id=batch["archive_id"],
                        candidate_checkpoint=journal.checkpoint(slot), before_write=before_write,
                        **({"fast_source_part": source_part} if source_part is not None else {}),
                        **({"publication_scope": publication_scope} if publication_scope else {}))
                except NodeProcessingPartialError as exc:
                    failures.extend({"slot": slot, **failure} for failure in exc.failures)
                    continue
                accumulate_commit_writes(aggregated, result)
                if journal.fast_extraction and result.get("degraded"):
                    aggregated.update(degraded=True, recovery_mode=result.get("recovery_mode", "partial"),
                                      reason=result.get("reason", "Fast extraction returned partial results"))
                    if result.get("fast_partial") and not non_fast_degraded:
                        aggregated["fast_partial"] = True
                    else:
                        non_fast_degraded = True
                        aggregated.pop("fast_partial", None)
                    aggregated.setdefault("failed_nodes", []).extend(
                        {"slot": slot, **failure} for failure in result.get("failed_nodes", []))
                if journal.fast_extraction and result.get("deferred_items"):
                    aggregated.setdefault("deferred_items", []).extend(
                        {"slot": slot, **item} for item in result.get("deferred_items", []))
        if failures:
            raise NodeProcessingPartialError([], failures)
        return aggregated

    def _complete_extraction_source(self, ctx, archive_id, reason):
        journal = self._extraction_retry._journal(ctx, archive_id)
        if journal is None:
            return {"ok": True, "status": "completed"}
        batch = journal.batch
        with source_only_recovery(ctx, archive_id, reason):
            result = self.after_turn({
                "_ctx": ctx, "sessionId": ctx.session_id, "wait": True,
                "forceExtract": True, "timeoutSeconds": 1200,
                "clientRequestId": batch["client_request_id"],
                "messages": deepcopy(batch["request_messages"]),
            })
        if result.get("status") == "failed":
            result.setdefault("retryable", True)
        return result

    def start_extraction_recovery(self):
        admission = getattr(self, "_admission", None)
        active = admission.store.status() if admission is not None else None
        if active and active['mode'] == 'import':
            return
        from service.extraction_recovery_discovery import ExtractionRecoveryDiscovery
        with self._init_lock:
            if self._extraction_discovery is None:
                self._extraction_discovery = ExtractionRecoveryDiscovery(
                    self._get_context_fs, self._extraction_recovery_account_ids,
                    projection_handler=self._refresh_write_outcomes)
                self._extraction_retry.start_discovery(self._extraction_discovery)

    def _extraction_recovery_account_ids(self, *, for_agfs_outbox=False):
        accounts = [self._default_account_id]
        registered_ids = set()
        scan_storage = not self._cfg.role_control_enabled
        if self._cfg.role_control_enabled:
            scan_storage = for_agfs_outbox and bool(self._cfg.root_api_key)
            keys = self.get_key_manager()
            registered = keys.get_accounts(strict=True) if for_agfs_outbox else keys.get_accounts()
            registered_ids = {item["account_id"] for item in registered if item.get("account_id")}
            accounts = [item["account_id"] for item in registered
                        if item.get("account_id") and item.get("status", "active") == "active"]
            # Root requests can create AGFS events before the account is registered.
            if self._cfg.root_api_key:
                if self._default_account_id not in registered_ids:
                    accounts.append(self._default_account_id)
        if scan_storage:
            fs = self._get_context_fs()
            enumerate_accounts = getattr(type(fs), "recovery_account_ids", None)
            if enumerate_accounts is not None:
                try:
                    discovered = list(enumerate_accounts(fs))
                except Exception as exc:
                    if not (for_agfs_outbox and self._cfg.role_control_enabled):
                        raise
                    # Keep this poll's registry snapshot and apply tenant selection below.
                    logger.warning("Failed to discover dynamic AGFS outbox accounts: %s", exc)
                else:
                    accounts.extend(account for account in discovered if account not in registered_ids)
        from core.tenant_selection import TenantSelection
        selection = TenantSelection.from_environment()
        return list(dict.fromkeys(account for account in accounts if selection.includes(account)))

    def _outbox_poll_accounts(self, store):
        accounts = self._extraction_recovery_account_ids(for_agfs_outbox=not self._use_sql_metadata)
        pending_accounts = getattr(type(store), "pending_account_ids", None)
        if pending_accounts is not None:
            accounts.extend(pending_accounts(store))
        return list(dict.fromkeys(accounts))

    @staticmethod
    def _supports_batch_claim(outbox_store) -> bool:
        """Safely detect SQL outbox implementations with batch-claim support."""
        instance_values = getattr(outbox_store, "__dict__", {})
        if "supports_batch_claim" in instance_values:
            return instance_values["supports_batch_claim"] is True
        return getattr(type(outbox_store), "supports_batch_claim", False) is True

    # -- RequestContext factory ------------------------------------------------

    def build_context(
        self,
        params: dict,
        identity: ResolvedIdentity | None = None,
        *,
        include_agent_visibility: bool = True,
    ) -> RequestContext:
        """Build RequestContext, allowing per-request overrides.

        Empty strings from the plugin are treated as absent, so defaults apply.
        """
        session_id = params.get("sessionId") or params.get("session_id") or "unknown"
        explicit_agent_id = params.get("agentId")
        user_id = params.get("userId") or params.get("user_id") or (identity.user_id if identity else None)
        if not user_id:
            # Inherit from session meta when caller doesn't supply userId
            mgr = self.get_session_manager()
            if mgr.has_session(session_id):
                user_id = mgr.get_or_create(session_id).meta.user_id
            if not user_id:
                user_id = self._default_user_id
        account_id = params.get("accountId") or params.get("account_id") or self._default_account_id
        logger.debug("build_context userId=%s (from params: %s)", user_id, params.get("userId"))

        if identity is not None:
            requested_agent_id = explicit_agent_id
            ctx = self.get_auth_service().build_request_context(
                identity,
                account_id=account_id,
                user_id=user_id,
                agent_id=requested_agent_id or "",
                session_id=session_id,
            )
            if ctx.role == Role.ROOT or (not include_agent_visibility and not requested_agent_id):
                visible = [ctx.user_space_name()]
                if requested_agent_id:
                    visible.append(f"agent:{requested_agent_id}")
                return RequestContext(
                    account_id=ctx.account_id,
                    user_id=ctx.user_id,
                    agent_id=ctx.agent_id,
                    session_id=ctx.session_id,
                    trace_id=ctx.trace_id,
                    role=ctx.role,
                    visible_owner_spaces=tuple(dict.fromkeys(v for v in visible if v)),
                )
            visible = [ctx.user_space_name()]
            visible_agent_ids = self.get_tenant_admin_service().list_visible_agent_ids(ctx.account_id, ctx.user_id, self._cfg)
            visible.extend(f"agent:{agent_id}" for agent_id in visible_agent_ids)
            if requested_agent_id and requested_agent_id not in set(visible_agent_ids):
                raise PermissionError(f"agent access denied: {requested_agent_id}")
            return RequestContext(
                account_id=ctx.account_id,
                user_id=ctx.user_id,
                agent_id=ctx.agent_id,
                session_id=ctx.session_id,
                trace_id=ctx.trace_id,
                role=ctx.role,
                visible_owner_spaces=tuple(dict.fromkeys(v for v in visible if v)),
            )

        requested_agent_id = explicit_agent_id or self._default_agent_id
        return RequestContext(
            account_id=account_id,
            user_id=user_id,
            agent_id=requested_agent_id,
            session_id=session_id,
            trace_id=str(uuid4()),
            role=Role.ROOT,
            visible_owner_spaces=(),
        )

    @_serialize_lazy_initialization("_control_store", check_cached_storage=True)
    def get_control_plane_store(self) -> ControlPlaneStore:
        if self._control_store is None:
            if self._use_sql_metadata:
                from server.sql_control_plane_store import SQLControlPlaneStore
                admission = getattr(self, '_admission', None)
                with admission.backend(write=True, content=False) if admission is not None else nullcontext():
                    store = SQLControlPlaneStore(pool=self._get_shared_sql_pool())
                if admission is not None:
                    # Control reads remain available; only durable mutations
                    # participate in business write admission.
                    for name in ('write_json', 'append_audit_log', 'create_account_with_admin',
                                 'set_account_status', 'write_code_workspace_sync_state',
                                 'mutate_code_workspace_sync_state', 'ensure_memorybot_agent'):
                        setattr(store, name, admission.wrap(getattr(store, name), write=True, backend=True, content=False))
                self._control_store = store
            elif self._select_agfs_backend():
                # Control reads remain available while business clients are drained.
                client = create_agfs_client(self._cfg, http_client_class=AGFSClient, with_pathlock=False)
                if getattr(self, '_admission', None) is not None:
                    from service.migration.service_admission import control_client
                    client = control_client(client, self._admission, self._mount_prefix)
                self._control_store = ControlPlaneStore(
                    mount_prefix=self._mount_prefix,
                    client=client,
                )
            else:
                self._control_store = ControlPlaneStore(
                    mount_prefix=self._mount_prefix,
                    local_root=os.path.join(os.getcwd(), ".ogmem_control"),
                )
        return self._control_store

    @_serialize_lazy_initialization("_internal_tool_usage_store")
    def get_internal_tool_usage_store(self) -> InternalToolUsageStore:
        if self._internal_tool_usage_store is None:
            self._internal_tool_usage_store = InternalToolUsageStore(self.get_control_plane_store())
        return self._internal_tool_usage_store

    @_serialize_lazy_initialization("_key_manager")
    def get_key_manager(self) -> APIKeyManager:
        if self._key_manager is None:
            self._key_manager = APIKeyManager(self.get_control_plane_store())
        return self._key_manager

    @_serialize_lazy_initialization("_auth")
    def get_auth_service(self) -> AuthService:
        if self._auth is None:
            self._auth = AuthService(self._cfg, self.get_key_manager())
        return self._auth

    @_serialize_lazy_initialization("_audit")
    def get_audit_service(self) -> AuditService:
        if self._audit is None:
            self._audit = AuditService(self.get_control_plane_store(), self._list_billing_policy_audit)
        return self._audit

    def _list_billing_policy_audit(self, account_id: str) -> list[dict]:
        if (billing := self._billing_service) is not None:
            return billing.store.list_rate_edit_audit(account_id)
        from billing.models import BillingConfig

        if self._uses_sql_billing_ledger(BillingConfig.from_ogmem_config(self._cfg).storage_backend):
            if self._use_sql_metadata or (pool := self._get_shared_sql_pool()) is None:
                return []
            from billing.sql_store import SQLBillingStore
            store = SQLBillingStore(pool=pool, ensure_tables=False)
        elif _HAS_AGFS:
            from billing.agfs_store import AGFSBillingStore
            store = AGFSBillingStore(client=self._get_agfs_client(), mount_prefix=self._mount_prefix, ensure_dirs=False)
        else:
            return []
        return store.list_rate_edit_audit(account_id)

    @_serialize_lazy_initialization("_tenant_admin")
    def get_tenant_admin_service(self) -> TenantAdminService:
        if self._tenant_admin is None:
            self._tenant_admin = TenantAdminService(
                self.get_key_manager(),
                self.get_control_plane_store(),
                self.get_audit_service(),
                checkpoint_sessions=self._checkpoint_account_sessions,
                discard_sessions=self._discard_account_sessions,
            )
            if self._admission is not None:
                self._tenant_admin.suspend_account = self._admission.wrap(
                    self._tenant_admin.suspend_account, write=True)
        return self._tenant_admin

    def _tenant_purge_enabled(self):
        from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn

        return bool(self._cfg.role_control_enabled and self._use_sql and
                    infer_sql_driver_for_dialect_or_dsn(
                        self._cfg.sql_dialect, self._cfg.sql_connection_string,
                    ).name == "psycopg2")

    @_serialize_lazy_initialization("_tenant_purge_service")
    def get_tenant_purge_service(self):
        if not self._tenant_purge_enabled():
            raise ControlPlaneDisabledError("Tenant deletion requires authenticated openGauss or PostgreSQL storage")
        if self._cfg.billing_storage_backend == "agfs":
            raise ControlPlaneDisabledError("Tenant deletion requires SQL billing storage")
        if self._tenant_purge_service is None:
            from server.tenant_purge import TenantPurgeService
            self._tenant_purge_service = TenantPurgeService(
                self._get_worker_sql_pool(), self.get_key_manager(), self.get_audit_service(),
                cleanup_external=self._purge_tenant_external,
                cleanup_indexes=self._purge_tenant_indexes,
                cleanup_cache=self._purge_tenant_cache,
            )
            if self._admission is not None:
                for name in ("request", "run_once"):
                    operation = self._admission.wrap(getattr(self._tenant_purge_service, name), write=True)
                    setattr(self._tenant_purge_service, name, operation)
            self._tenant_purge_service.start()
        return self._tenant_purge_service

    _SCENE_LEXICAL_TABLE = "scene_lexical_v1"

    def _scene_lexical_config(self):
        from copy import copy

        lexical_config = copy(self._cfg)
        lexical_config.retrieval_lexical_options = {
            **self._cfg.retrieval_lexical_options,
            "table_name": self._SCENE_LEXICAL_TABLE,
        }
        return lexical_config

    def _purge_tenant_external(self, account_id):
        from memorybot.config import BotConfig
        from memorybot.tenant_cleanup import purge_account_files
        pool = self._get_worker_sql_pool()
        bot_files = purge_account_files(account_id, config=BotConfig.load(ogmem=self._cfg), pool=pool)
        if self._cfg.knowledge_base.mode != "external":
            from server.document_resource_store import SQLDocumentResourceStore
            bindings = SQLDocumentResourceStore(pool)
            backends = {base.backend for base, _ in bindings.catalog.list(account_id)}
            backends.update(backend for backend, _ in bindings.list_unbound_namespaces(account_id))
            if any(backend.startswith("external/") for backend in backends):
                raise ControlPlaneDisabledError("External knowledge-base settings are required for tenant cleanup")
            return {"bot_files": bot_files}
        from server.document_resource_runtime import create_document_resource_runtime
        runtime = create_document_resource_runtime(self._cfg, pool=pool)
        return {**runtime.purge_account(account_id, pool=pool), "bot_files": bot_files}

    def _purge_scene_lexical_index(self, account_id, lexical):
        scene_index = getattr(self._scene_source, "candidate_index", None)
        if scene_index is not None and getattr(scene_index, "initialized", True):
            purge = getattr(scene_index, "delete_account_data", None)
            if callable(purge):
                return purge(account_id)
        if not self._cfg.retrieval_uses_lexical_projection:
            return None
        if self._cfg.retrieval_lexical_options.get("table_name") == self._SCENE_LEXICAL_TABLE:
            return None
        from providers.lexical_index.sql_index import SQLNativeProjectionStore

        if isinstance(lexical, SQLNativeProjectionStore):
            deleted = lexical.delete_account_data(account_id, table_name=self._SCENE_LEXICAL_TABLE)
            invalidate = getattr(scene_index, "invalidate_account", None)
            if callable(invalidate):
                invalidate(account_id)
            return deleted
        if not self._cfg.scene_enabled or self._cfg.retrieval_lexical_provider == "sqlite_fts":
            return None
        from providers.lexical_index.factory import create_lexical_index

        created = self._guard_storage(create_lexical_index(self._scene_lexical_config()))
        try:
            return purge_lexical_account(created, account_id)
        finally:
            created.close()

    def _purge_tenant_indexes(self, account_id):
        result = {}
        vector = self._get_shared_vector_index()
        purge = getattr(vector, "purge_account_data", None) or getattr(vector, "delete_account_data", None)
        if callable(purge):
            result["vector"] = purge(account_id)
        lexical = self._lexical_index
        if lexical is None and self._cfg.retrieval_uses_lexical_projection:
            self._get_shared_projection_index()
            lexical = self._lexical_index
        if lexical is not None:
            result["lexical"] = purge_lexical_account(lexical, account_id)
        scene_lexical = self._purge_scene_lexical_index(account_id, lexical)
        if scene_lexical is not None:
            result["scene_lexical"] = scene_lexical
        return result

    def _purge_tenant_cache(self, account_id):
        from providers.embedder.openai_embedder import CachedOpenAIEmbedder
        from providers.llm.openai_llm import CachedOpenAILLM
        for provider in (self._embedder, self._llm):
            if isinstance(provider, (CachedOpenAIEmbedder, CachedOpenAILLM)):
                provider.clear_cache(account_id)
        self._discard_account_sessions(account_id)
        if self._code_retrieval_service is not None:
            self._code_retrieval_service.invalidate(account_id)
        scene_index = getattr(self._scene_source, "candidate_index", None)
        invalidate = getattr(scene_index, "invalidate_account", None)
        if callable(invalidate):
            invalidate(account_id)
        return {"account_id": account_id}

    def _read_profile(self, ctx: RequestContext) -> str:
        """Read user profile L2 content directly from storage.

        Profile may be stored as a single node or as field-level child nodes
        (e.g. profile/name, profile/location, profile/identity). This method
        handles both: if the profile node has content, use it; otherwise
        enumerate children and concatenate their content.
        """
        try:
            fs = self._get_context_fs()
            if fs is None:
                return ""
            profile_uri = f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/profile"
            # Try reading as a single node first
            if fs.exists(profile_uri, ctx):
                node = fs.read_node(profile_uri, ctx)
                if node.content:
                    return node.content

            # Field-level split: enumerate children and read each
            try:
                children = fs.list_children(profile_uri, ctx)
            except Exception as exc:
                logger.error("list_children failed in _read_profile: %s", exc)
                raise

            if not children:
                return ""

            parts = []
            for child_uri in children:
                if fs.exists(child_uri, ctx):
                    child_node = fs.read_node(child_uri, ctx)
                    if child_node.content:
                        # Extract field name from URI for labeling
                        field_name = child_uri.rstrip("/").split("/")[-1]
                        parts.append(f"- {field_name}: {child_node.content.strip()}")

            return "\n".join(parts) if parts else ""
        except Exception as exc:
            logger.error("_read_profile failed for %s: %s", ctx.user_id, exc, exc_info=True)
            raise

    def _collect_archives(self, ctx: RequestContext, token_budget: TokenBudget) -> tuple[list[ArchiveRef], list[ArchiveRef]]:
        """Collect session archives with distance-based graduated compression.

        Tier 1 (latest): full overview.  Tier 2 (older): abstract only.
        """
        try:
            store = self._get_archive_store()
            if store is None:
                return [], []

            entries = store.list_archives(session_id=ctx.session_id, ctx=ctx)
            return build_archive_refs(entries, token_budget)
        except Exception as exc:
            logger.warning("_collect_archives failed: %s", exc, exc_info=True)
            return [], []


    def _search_working_set(
        self,
        query: str,
        ctx: RequestContext,
        *,
        fatal_errors: tuple[type[BaseException], ...] = (),
        observation=None,
    ) -> tuple[list[dict], list[dict], dict]:
        """Search memory and historical summaries using the configured retrieval pipeline.

        All categories → structured items for retrievedEvidence.
        session_summary only, top_k=1 → historical retrieval evidence.

        Returns (structured_items, summary_items, stats).
        """
        items = []
        summary_items = []
        stats: dict = {}
        summary_futures = []
        fallback_exc = None
        try:
            from fs.sql_adapter.session_mutation import active_session_guard

            read_api = self.get_read_api()
            agfs_retrieval = self._agfs_retrieval_enabled
            query_vector = (
                None if agfs_retrieval
                else read_api.prepare_query_vector(query, fatal_errors=fatal_errors)
            )
            if self._cfg.retrieval_decision_rerank_enabled:
                stats["decision_query_vector_available"] = bool(query_vector)
            graph_kwargs = dict(include_debug=True,collect_graph_supplement=True) if self._graph_enabled() else {}
            summary_search = partial(
                read_api.search_memory, query=query, ctx=ctx, top_k=1,
                categories=["session_summary"], fill_content_for_top_k=0,
                mode="QUICK", query_vector=query_vector,
            )
            if not agfs_retrieval and active_session_guard() is None:
                bind = getattr(getattr(self, "_admission", None), "bind_joined_read", None)
                if bind is not None:
                    summary_search = bind(summary_search)
                submit_joined_read(_COMPOSE_SEARCH_POOL, summary_futures, summary_search)

            # Structured nodes and summaries keep independent result quotas.
            if self._cfg.skill_sedimentation_enabled:
                result = self._search_without_generated_skills(
                    read_api, query=query, ctx=ctx, top_k=15, query_vector=query_vector,
                    fill_content_for_top_k=0,
                )
            else:
                result = read_api.search_memory(
                    query=query, ctx=ctx, top_k=15,
                    query_vector=query_vector,
                    fill_content_for_top_k=5 if self._graph_enabled() else 0, mode="QUICK",
                    _include_message_evidence=False,
                    **graph_kwargs,
                    hints={"include_all_memories": True},
                )
            if observation:
                observation.search(result, "agfs" if agfs_retrieval else "vector", 15)
            if agfs_retrieval and result is not None:
                stats["retrieval"] = {"mode": "vector_free", "status": "partial" if result.partial else "complete"}
            if self._graph_enabled() and result is not None and result.trace is not None:
                stats["graph_expansion"] = dict(result.trace.graph_expansion)
            if result and result.hits:
                ordinary_hits = list(result.hits)
                stats["hit_count"] = len(ordinary_hits)
                stats["hit_categories"] = list(
                    {h.category for h in ordinary_hits if h.category}
                )

                items = [
                    {
                        "uri": h.uri,
                        "abstract": h.abstract or "",
                        "overview": h.overview or "",
                        "content": h.content_excerpt or "",
                        "score": h.score,
                        "category": h.category,
                        "metadata": dict(h.metadata or {}),
                    }
                    for h in ordinary_hits
                ]
                if self._graph_enabled():
                    vector_items = [i for i in items if i["metadata"].get("retrieval_origin") != "graph_neighbor"]
                    graph_items = [i for i in items if i["metadata"].get("retrieval_origin") == "graph_neighbor"]
                    items = self._truncate_by_score_gap(vector_items) + graph_items
                elif not agfs_retrieval:
                    items = self._truncate_by_score_gap(items)
                if observation:
                    observation.score_gap = {
                        memory_identity(h.uri, h.metadata) for h in ordinary_hits
                    } - {memory_identity(i["uri"], i["metadata"]) for i in items}

            if getattr(self._cfg, "code_retrieval_enabled", False):
                decision = classify_code_retrieval_intent(query)
                stats["code_intent"] = {
                    "is_code": decision.is_code,
                    "reasons": list(decision.reasons),
                    "blocked_by": list(decision.blocked_by),
                }
                if decision.is_code:
                    try:
                        code_items, code_stats = self._get_code_retrieval_service().search(
                            query,
                            ctx,
                            top_k=8,
                        )
                        items.extend(code_items)
                        stats.update(code_stats)
                    except Exception as exc:
                        if observation:
                            observation.failure(exc)
                        stats["code_retrieval_error"] = type(exc).__name__
                        logger.warning(
                            "Code retrieval degraded account=%s error=%s",
                            ctx.account_id,
                            type(exc).__name__,
                        )

            # Historical session summary with source provenance.
            try:
                summary_result = summary_futures[0].result() if summary_futures else summary_search()
                if observation:
                    observation.search(summary_result, "summary", 1)
                if agfs_retrieval and summary_result is not None and summary_result.partial:
                    stats["retrieval"] = {"mode": "vector_free", "status": "partial"}
                if summary_result and summary_result.hits:
                    summary_items = [
                        {
                            "uri": h.uri,
                            "abstract": h.abstract or "",
                            "overview": h.overview or "",
                            "content": h.content_excerpt or "",
                            "score": h.score,
                            "category": h.category,
                            "metadata": dict(h.metadata or {}),
                        }
                        for h in summary_result.hits
                    ]
                    logger.info(
                        "L0 summary search: found=%d score=%.3f",
                        len(summary_items),
                        summary_items[0]["score"] if summary_items else 0,
                    )
            except fatal_errors:
                raise
            except Exception as exc:
                if observation:
                    observation.failure(exc)
                logger.debug("L0 summary search failed: %s", exc)
        except fatal_errors:
            raise
        except Exception as exc:
            fallback_exc = exc
        finally:
            if summary_futures:
                wait(summary_futures)

        if fallback_exc is not None:
            if fatal_errors:
                for fut in summary_futures:
                    if not fut.cancelled():
                        error = fut.exception()
                        if isinstance(error, fatal_errors):
                            raise error
            if observation:
                observation.failure(fallback_exc)
            logger.warning("Working set search failed: %s", fallback_exc)
            return (
                [],
                [],
                {
                    "decision_query_vector_available": stats.get(
                        "decision_query_vector_available", False
                    )
                },
            )
        return items, summary_items, stats

    def _search_without_generated_skills(
        self,
        read_api,
        *,
        query: str,
        ctx: RequestContext,
        top_k: int,
        fill_content_for_top_k: int,
        query_vector: list[float] | None = None,
    ):
        """Search ordinary memories and legacy skills before applying top-k.

        Generated skills are consumed through the explicit skill catalog. Legacy
        or user-authored skill memories retain their pre-feature compose behavior.
        """

        search_top_k = min(
            int(getattr(self._cfg, "retrieval_max_top_k", top_k)),
            max(
                top_k,
                top_k * int(getattr(self._cfg, "retrieval_candidate_pool_multiplier", 3)),
                int(getattr(self._cfg, "retrieval_min_candidate_pool_size", top_k)),
            ),
        )
        result = read_api.search_memory(
            query=query,
            ctx=ctx,
            top_k=search_top_k,
            fill_content_for_top_k=fill_content_for_top_k,
            mode="QUICK",
            _include_message_evidence=False,
            **(dict(include_debug=True,collect_graph_supplement=True) if self._graph_enabled() else {}),
            hints={"include_all_memories": True},
            **({"query_vector": query_vector} if query_vector is not None else {}),
        )
        if result is None:
            return None
        candidates = [
            hit
            for hit in (getattr(result, "hits", []) or [])
            if (getattr(hit, "metadata", {}) or {}).get("ogmemory_generated") is not True
        ]
        graph_hits = []
        if self._graph_enabled():
            graph_hits = [h for h in candidates if h.metadata.get("retrieval_origin") == "graph_neighbor"]
            candidates = [h for h in candidates if h.metadata.get("retrieval_origin") != "graph_neighbor"]
        candidates.sort(
            key=lambda hit: float(
                getattr(hit, "ranking_score", None)
                if getattr(hit, "ranking_score", None) is not None
                else getattr(hit, "score", 0.0)
            ),
            reverse=True,
        )
        deduped = {}
        for hit in candidates:
            deduped.setdefault(memory_identity(hit.uri, getattr(hit, "metadata", None)), hit)
        result.hits = list(deduped.values())[:top_k]
        seen = set(deduped)
        for hit in graph_hits:
            identity = memory_identity(hit.uri, getattr(hit, "metadata", None))
            if identity not in seen:
                result.hits.append(hit)
                seen.add(identity)
        return result

    @staticmethod
    def _truncate_by_score_gap(items: list[dict], min_keep: int = 3, gap_ratio: float = 0.10) -> list[dict]:
        """Truncate items at the largest score gap.

        Finds the biggest relative score drop between consecutive items.
        Keeps at least min_keep items. If no significant gap, returns all.
        """
        if len(items) <= min_keep:
            return items

        scores = [it["score"] for it in items]
        max_gap_idx = min_keep - 1
        max_gap = 0.0

        for i in range(min_keep - 1, len(scores) - 1):
            if scores[i] > 0:
                gap = (scores[i] - scores[i + 1]) / scores[i]
                if gap > max_gap:
                    max_gap = gap
                    max_gap_idx = i

        if max_gap >= gap_ratio:
            return items[: max_gap_idx + 1]

        return items


    # -- System prompt builder (KV-cache friendly) ----------------------------

    def _format_profile(
        self,
        profile: str,
        budget: dict[str, int],
    ) -> str:
        """Build stable identity context (Profile only) → systemPromptAddition.

        This is the MOST stable layer — changes only when user profile updates.
        Fully KV-cacheable across all turns and sessions.
        """
        if not profile:
            return ""

        max_tokens = budget.get("identity", 5000)
        text = f"## Profile\n{profile}"
        max_chars = max_tokens * 4
        if len(text) > max_chars:
            text = text[:max_chars]
        return text

    def _format_archives(
        self,
        latest_archives: list[ArchiveRef],
        pre_archives: list[ArchiveRef],
        budget: dict[str, int],
    ) -> str:
        """Build episodic history context (Archives only) → systemPromptSuffix prefix.

        Goes into systemPromptSuffix BEFORE session state. Semi-stable:
        only changes when sessions are archived (not every turn).
        """
        max_tokens = budget.get("archive", 40000)

        archive_parts: list[str] = []
        if latest_archives:
            latest = latest_archives[0]
            if latest.overview:
                archive_parts.append(f"### Latest Session\n{latest.overview}")
        if pre_archives:
            lines = ["### Previous Sessions"]
            for ref in pre_archives:
                lines.append(f"- {ref.archive_id}: {ref.abstract}")
            archive_parts.append("\n".join(lines))

        if not archive_parts:
            return ""

        text = "## Archive History\n" + "\n".join(archive_parts)
        max_chars = max_tokens * 4
        if len(text) > max_chars:
            text = text[:max_chars]
        return text

    def _format_working_set(
        self, working_set: list[dict], budget: dict[str, int], *,
        query: str = "", delivery_stats: dict | None = None, allowed_ranges=None, observation=None,
    ) -> str:
        """Build DYNAMIC working set as user message content.

        This goes into memoryUserMessage and changes every turn.
        Placed in user message so KV cache for stable system prompt
        prefix is preserved across turns.

        Args:
            working_set: List of retrieved memory items
            budget: dict allocation from allocate()
        """
        working_set_budget = budget.get("working_set", 20000)
        max_chars = max(0, working_set_budget * 4)
        if observation:
            observation.budget = max_chars
        if not working_set:
            return ""
        fragments = observation.fragments if observation else None
        ws_lines = [
            "## Retrieved Memories",
            "The following memories were retrieved from the user's long-term memory. "
            "Use them to answer the user's question. If the answer is found in these memories, respond based on them.",
            "",
        ]
        header_line_count = len(ws_lines)
        graph_items = [item for item in working_set
                       if (item.get("metadata") or {}).get("retrieval_origin") == "graph_neighbor"]
        working_set = [item for item in working_set
                       if (item.get("metadata") or {}).get("retrieval_origin") != "graph_neighbor"]
        code_items = [item for item in working_set if item.get("category") == "code"]
        ordinary_items = [item for item in working_set if item.get("category") != "code"]
        if code_items:
            locator_entries = format_code_evidence_entries(
                code_items,
                body_budget_chars=0,
            )
            reserved_chars = len("\n".join(ws_lines + locator_entries))
            code_body_budget = max(
                0,
                max_chars - reserved_chars - len(code_items),
            )
            ws_lines.extend(
                format_code_evidence_entries(
                    code_items,
                    body_budget_chars=code_body_budget,
                    rendered_entries=observation.code_entries if observation else None,
                )
            )

        if ordinary_items:
            reserved_chars = len("\n".join(ws_lines)) + 1
            ordinary_budget = max(0, max_chars - reserved_chars)
            embedder_factory = None if getattr(self, "_agfs_retrieval_enabled", False) else self._get_shared_embedder
            evidence, selection_stats = select_evidence(
                ordinary_items, query, ordinary_budget, allowed_ranges=allowed_ranges,
                embedder_factory=embedder_factory, fragments=fragments,
                replay=observation.replay if observation else None,
            )
            if delivery_stats is not None:
                delivery_stats.update(selection_stats)
            if evidence:
                ws_lines.append(evidence)
            elif not code_items and not graph_items:
                return ""
        ws_text = "\n".join(ws_lines)
        if len(ws_text) > max_chars and working_set_budget > 100:
            if not code_items:
                ws_text = ws_text[:max_chars]
            else:
                code_end = header_line_count + len(code_items)
                protected_lines = ws_lines[:code_end]
                protected_text = "\n".join(protected_lines)
                remaining = max(0, max_chars - len(protected_text) - 1)
                ordinary_text = "\n".join(ws_lines[code_end:])
                ws_text = protected_text
                if remaining and ordinary_text:
                    ws_text += "\n" + ordinary_text[:remaining]
        if delivery_stats is not None:
            delivery_stats.setdefault("delivered_uris", []).extend(
                canonical_uri(item.get("uri", "")) for item in code_items
            )
        # Reuse dev's source-preserving renderer, but graph additions must not
        # consume its original 15-candidate quota or rewrite its evidence prefix.
        for item in graph_items:
            body_budget = sum(len(str(item.get(k) or "")) for k in
                              ("uri", "abstract", "overview", "content", "category")) + 4096
            additions = [] if fragments is not None else None
            evidence, graph_stats = select_evidence(
                [item], "", body_budget, allowed_ranges=allowed_ranges, fragments=additions,
            )
            addition = "\n\n" + evidence if evidence else ""
            if addition and len(ws_text) + len(addition) <= max_chars:
                ws_text += addition
                if fragments is not None:
                    fragments.extend(additions)
                if delivery_stats is not None:
                    delivery_stats.setdefault("delivered_uris", []).extend(graph_stats["delivered_uris"])
            elif addition and observation:
                observation.budget_dropped = True
        return ws_text

    def _get_session_state(
        self,
        session_id: str,
        ctx: RequestContext,
        *,
        quota: QuotaDecision | None = None,
    ) -> SessionWindowState:
        """Get or compress session window state (Layer 2)."""
        mgr = self.get_session_manager()
        buf = mgr.get_or_create(session_id, ctx=ctx)

        mgr.load_session_state(session_id, ctx)
        window_state = buf.window_state
        window_state.last_accessed_at = _dt.now(UTC).isoformat()
        self._sync_session_state_bridge_if_due(session_id, buf, window_state)
        mgr.update_window_state(session_id, window_state)

        if not getattr(self._cfg, "rolling_compress_enabled", False):
            return window_state

        if not buf.should_compress():
            return window_state

        llm_disabled = quota is not None and quota.mode == "enforce" and (
            quota.degraded_flags.get("rolling_compress_llm") is False
        )
        fallback_enabled = getattr(self._cfg, "rolling_compress_fallback_enabled", False)
        if llm_disabled and not fallback_enabled:
            return window_state

        try:
            compressor = RollingCompressor(
                llm=None if llm_disabled else self.get_llm(),
                fallback_enabled=fallback_enabled,
            )
            window_state = compressor.compress(
                buf.messages,
                window_state,
                session_state=(
                    mgr.get_session_state()
                    if getattr(self._cfg, "session_state_bridge_enabled", True)
                    else None
                ),
                session_id=session_id,
            )
            mgr.update_window_state(session_id, window_state)
            logger.info(
                "Session window compressed: session=%s turns=%d tokens=%d",
                session_id,
                window_state.turn_count_at_last_compress,
                window_state.token_count_at_last_compress,
            )
        except Exception as exc:
            logger.warning("Session window compression failed: %s", exc)

        return window_state

    def _sync_session_state_bridge_if_due(
        self,
        session_id: str,
        buf,
        window_state: SessionWindowState,
    ) -> bool:
        if not getattr(self._cfg, "session_state_bridge_enabled", True):
            return False
        try:
            session_state = self.get_session_manager().get_session_state()
            version = session_state.get_version(session_id)
            if version == window_state.session_state_version:
                return False

            interval = _positive_int(
                getattr(self._cfg, "session_state_sync_interval_turns", 1),
                1,
            )
            synced_turn_count = getattr(window_state, "session_state_sync_turn_count", 0)
            if synced_turn_count > 0 and (buf.turn_count - synced_turn_count) < interval:
                return False

            from session.session_state_bridge import apply_session_state_bridge

            return apply_session_state_bridge(
                window_state,
                session_state,
                session_id,
                turn_count=buf.turn_count,
            )
        except Exception as exc:
            logger.warning("SessionState bridge sync failed: %s", exc)
            return False

    def _format_session_state(
        self,
        window_state: SessionWindowState,
        budget: dict[str, int],
    ) -> str:
        """Build Layer 2 session state suffix for system prompt.

        Goes into systemPromptSuffix — updated atomically every N turns.
        Placed at end of system prompt so KV cache for stable prefix
        (Layer 1) is preserved; only this suffix chunk changes.

        Args:
            window_state: Current session window state
            budget: dict allocation from allocate()
        """
        sections: list[str] = []

        if window_state.active_task:
            sections.append(f"## Active Task\n{window_state.active_task}")

        if window_state.skills_text:
            sections.append(f"## Skills Summary\n{window_state.skills_text}")

        if window_state.confirmed_constraints:
            items = "\n".join(f"- {c}" for c in window_state.confirmed_constraints[:5])
            sections.append(f"## Confirmed Constraints\n{items}")

        if window_state.recent_decisions:
            items = "\n".join(f"- {d}" for d in window_state.recent_decisions[:5])
            sections.append(f"## Recent Decisions\n{items}")

        if window_state.open_loops:
            items = "\n".join(f"- {loop}" for loop in window_state.open_loops[:5])
            sections.append(f"## Open Loops\n{items}")

        if window_state.compressed_text:
            sections.append(f"## Recent Session Summary\n{window_state.compressed_text}")

        if not sections:
            return ""

        combined = "\n\n".join(sections)

        session_state_budget = budget.get("session_state", 10000)

        # Truncate to budget
        max_chars = session_state_budget * 4
        if len(combined) > max_chars:
            combined = combined[:max_chars]
        return combined

    # -- Token estimation -----------------------------------------------------

    def _estimate_tokens(self, messages: list[dict]) -> int:
        """Estimate token count for a list of messages.

        Uses CJK-aware estimation: ~1.5 chars/token for CJK, ~4 chars/token for English.
        """
        total_chars = 0
        cjk_chars = 0
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, str):
                total_chars += len(content)
                cjk_chars += sum(1 for c in content if '\u4e00' <= c <= '\u9fff' or '\u3400' <= c <= '\u4dbf')
            elif isinstance(content, list):
                for block in content:
                    text = block.get("text", "") if isinstance(block, dict) else (block if isinstance(block, str) else "")
                    total_chars += len(text)
                    cjk_chars += sum(1 for c in text if '\u4e00' <= c <= '\u9fff' or '\u3400' <= c <= '\u4dbf')
        # CJK: ~1.5 chars/token, English: ~4 chars/token
        cjk_tokens = int(cjk_chars / 1.5)
        en_tokens = (total_chars - cjk_chars) // 4
        return cjk_tokens + en_tokens

    # -- Lazy resource getters ------------------------------------------------

    @_serialize_lazy_initialization("_projection_index")
    def _get_shared_projection_index(self):
        """Return the outbox sink for the configured retrieval projections."""
        if self._projection_index is None:
            # Use the same conservative identity as the session mutation guard.
            from fs.sql_adapter.pool import sql_connections_match
            pool = None
            vector_dsn = getattr(self._provider_cfg, "opengauss_connection_string", None)
            vector_schema_dsn = getattr(self._cfg, "vector_db_schema_connection_string", None)
            if (self._use_sql
                    and str(self._provider_cfg.vector_db_type).strip().casefold() == "opengauss"
                    and self._cfg.sql_dialect in {"auto", "postgresql", "opengauss"}
                    and sql_connections_match(vector_dsn, self._cfg.sql_connection_string)
                    and (
                        not vector_schema_dsn
                        or sql_connections_match(vector_schema_dsn,
                                                 self._cfg.sql_schema_connection_string)
                    )):
                pool = self._get_shared_sql_pool()
            vector_index = None
            if not self._agfs_retrieval_enabled:
                vector_index = (self._provider_cfg.create_vector_index(pool=pool) if pool is not None
                                else self._provider_cfg.create_vector_index())
            from providers.composite_index import create_projection_writer

            projection_index = create_projection_writer(self._cfg, vector_index)
            if self._cfg.retrieval_uses_lexical_projection:
                self._lexical_index = self._guard_storage(projection_index.lexical_index)
            # Publish the resource tree only after required lexical
            # initialization succeeds, so transient failures remain retryable.
            self._vector_index = self._guard_storage(vector_index)
            self._projection_index = self._guard_storage(projection_index)
            logger.info("Retrieval projections ready: vector=%s lexical=%s",
                        type(vector_index).__name__, self._cfg.retrieval_lexical_provider)
        return self._projection_index

    def _get_shared_vector_index(self):
        """Return the shared vector index for vector queries and prefetch."""
        if self._vector_index is None:
            self._get_shared_projection_index()
        return self._vector_index

    @_serialize_lazy_initialization("_lexical_backfill")
    def _get_lexical_backfill(self):
        """Return the lifecycle-owned lexical backfill coordinator."""
        if not self._cfg.retrieval_uses_lexical_projection:
            return None
        if self._lexical_backfill is None:
            if self._lexical_index is None:
                self._get_shared_projection_index()
            from index.index_record_builder import build_agfs_lexical_records, build_index_records
            from providers.lexical_backfill import LexicalBackfill

            if self._use_sql_metadata:
                from fs.sql_adapter.node_scanner import SQLCanonicalNodeScanner

                bridge = self._get_space_content_store()
                scanner = SQLCanonicalNodeScanner(
                    self._get_shared_sql_pool(),
                    hydrate_nodes=bridge.hydrate_nodes if bridge is not None else None,
                )
            else:
                from fs.agfs_adapter.node_scanner import AGFSCanonicalNodeScanner

                fs = self._get_context_fs()
                scanner = AGFSCanonicalNodeScanner(fs, outbox=self._get_outbox_store(fs))
            builder = build_agfs_lexical_records if self._agfs_retrieval_enabled else build_index_records
            record_builder = builder
            if not self._use_sql_metadata and getattr(fs, "dreaming_enabled", False) is True:
                from commit.dreaming import projection_hidden

                def record_builder(node):
                    return [] if projection_hidden(node.metadata, _dt.now(UTC)) else builder(node)

            self._lexical_backfill = LexicalBackfill(
                scanner,
                self._lexical_index,
                record_builder=record_builder,
                page_size=getattr(self._cfg, "retrieval_backfill_page_size", 500),
            )
        return self._lexical_backfill

    @_serialize_lazy_initialization("_embedder")
    def _get_shared_embedder(self):
        """Lazy-init shared embedder (same instance for read + outbox worker)."""
        if self._embedder is None:
            self._embedder = self._bind_model_usage(self._provider_cfg.create_embedder())
            logger.info("Shared embedder ready: %s", type(self._embedder).__name__)
        return self._embedder

    @_serialize_lazy_initialization("_candidate_code_embedder")
    def _get_candidate_code_embedder(self):
        """Return the candidate-local embedder without a cross-query result cache."""

        if self._candidate_code_embedder is None:
            candidate_config = replace(self._provider_cfg, enable_cache=False)
            self._candidate_code_embedder = self._bind_model_usage(candidate_config.create_embedder())
            logger.info(
                "Candidate-local code embedder ready: %s",
                type(self._candidate_code_embedder).__name__,
            )
        return self._candidate_code_embedder

    @_serialize_lazy_initialization("_bm25_index")
    def _get_shared_bm25_index(self) -> Bm25Index:
        """Lazy-init the code branch's shared application-level BM25 index."""
        bm25_index = self._bm25_index
        if bm25_index is not None:
            return bm25_index
        with self._bm25_index_lock:
            bm25_index = self._bm25_index
            if bm25_index is None:
                bm25_index = Bm25Index()
                self._bm25_index = bm25_index
                logger.info("Shared BM25 index ready")
            return bm25_index

    def _dreaming_source(self, source_ref, ctx):
        from core.errors import NodeBrokenError, NodeNotFoundError

        trace_uri, _, ordinal = source_ref.partition("#event-")
        if trace_uri.startswith(f"ctx://{ctx.account_id}/traces/"):
            store = self._get_trace_event_store()
            if store is None or not store.dreaming_trace_is_visible(trace_uri, ctx):
                return None
            events = []
            for page in iter_skill_trace_pages(store, account_id=ctx.account_id, evidence_uri=trace_uri):
                events.extend(page["events"])
            if not ordinal:
                return events
            from extraction.agent_memory import agent_source_body, project_trace

            for lane in project_trace(events).values():
                for event in lane:
                    if str(event["ordinal"]) == ordinal:
                        return agent_source_body(event)
            return None
        fs = self._get_context_fs()
        path = source_ref.removeprefix("ctx://").split("/")
        archive_uri = (source_ref.startswith("ctx://") and len(path) == 5
                       and path[1] == "sessions" and path[3] == "history")
        if source_ref.startswith("ctx://") and not archive_uri:
            try:
                return fs.read_node(source_ref, ctx)
            except (AccessDeniedError, NodeNotFoundError, NodeBrokenError):
                return None
        archive_id = path[-1] if archive_uri else source_ref
        if not _re.fullmatch(r"[A-Za-z0-9_-]+", archive_id):
            return None
        store = self._get_archive_store()
        if store is None:
            return None
        locate = getattr(fs, "find_dreaming_archive_uri", None)
        if callable(locate):
            uri = locate(archive_id, ctx)
            if not uri or (archive_uri and uri != source_ref):
                return None
            return store.read_archive(uri.split("/")[-3], archive_id, ctx)
        if archive_uri:
            return None
        if ctx.agent_id == "outbox-worker":
            read_evidence = getattr(type(store), "read_user_archive_evidence", None)
            if read_evidence is not None:
                return read_evidence(store, archive_id, ctx)
            ctx = replace(ctx, agent_id="")
        return store.read_archive_by_id(archive_id, ctx)

    def _process_utility_rebuild(self, event):
        from core.feedback import FeedbackAuthorizationPending, feedback_owners, feedback_scope
        from fs.sql_adapter.feedback_store import SQLFeedbackStore

        # The queue identifies the owner, never the role or the current grants.
        owner = event.payload["context"]
        account, user, agent = owner["account_id"], owner["user_id"], owner["agent_id"]
        if not event.uri.startswith(f"ctx://{account}/users/{user}/"):
            raise PermissionError("Unrelated feedback event owner")
        store = SQLFeedbackStore(self._get_shared_sql_pool(), ensure=False, cfg=self._cfg)
        ctx = RequestContext(account, user, agent, "", event.event_id)
        authz_rev = None
        if self._cfg.role_control_enabled:
            with store._cursor(ctx, write=False) as cur:
                cur.execute(
                    "SELECT a.authz_rev FROM cp_users u JOIN cp_accounts a ON a.account_id=u.account_id "
                    "WHERE u.account_id=%s AND u.user_id=%s AND u.status='active' AND a.status='active'",
                    (account, user),
                )
                row = cur.fetchone()
                if not row:
                    raise FeedbackAuthorizationPending("Inactive feedback owner")
                authz_rev = row[0]
            visible = self.get_tenant_admin_service().list_visible_agent_ids(account, user, self._cfg)
            allowed = {ctx.user_space_name(), *(f"agent:{v}" for v in visible)}
            original = replace(ctx, visible_owner_spaces=tuple(owner.get("visible_owner_spaces", ())))
            if agent not in visible or not feedback_owners(original).issubset(allowed):
                raise FeedbackAuthorizationPending("Feedback agent access denied")
            # Older revocation jobs only named the user. The store checks the exact scope hash.
            scope = event.payload.get("scope_id")
            if not scope or scope == feedback_scope(original):
                ctx = original
            elif scope != feedback_scope(ctx):
                ctx = replace(ctx, visible_owner_spaces=tuple(allowed))
        store.rebuild_from_event(ctx, event.event_id, expected_authz_rev=authz_rev)

    def _create_outbox_worker(self, fs):
        from commit.dreaming import Dreaming
        from index.outbox_worker import OutboxWorker

        agfs_retrieval = self._agfs_retrieval_enabled
        directory_summary_enabled = bool(getattr(self._cfg, "directory_summary_enabled", False))
        worker = OutboxWorker(
            vector_index=(self._get_shared_projection_index()
                          if not agfs_retrieval or self._cfg.retrieval_uses_lexical_projection else None),
            embedder=None if agfs_retrieval else self._get_shared_embedder(),
            fs=fs,
            dreaming=Dreaming(
                fs, enqueue_after_projection=not self._use_sql_metadata,
                llm=self.get_llm(), outbox=self._get_outbox_store(fs),
                allow_merge=self._cfg.storage_backend != "agfs" or not self._graph_enabled(),
                read_source=self._dreaming_source, access_stats=self._dreaming_access.get_stats,
                access_guard=self._dreaming_access.guard,
            )
                if getattr(fs, "dreaming_enabled", False) is True else None,
            llm=self.get_llm() if directory_summary_enabled else None,
            directory_summary_enabled=directory_summary_enabled,
            evaluate_billing_quota=(
                self._evaluate_billing_quota if getattr(self._cfg, "billing_enabled", False) else None
            ),
            agent_memory_handler=self._process_agent_memory,
            feedback_handler=(self._process_feedback if self.supports_feedback_observation() else None),
            edge_projection_components=self._graph_projection_components(),
            memory_projection_handler=self._scene_projection_changed
                if self._cfg.scene_enabled and self._cfg.scene_generation_enabled else None,
            bm25_index=(
                self._get_shared_bm25_index()
                if getattr(self._cfg, "code_retrieval_enabled", False)
                else None
            ),
        )
        if self._use_sql_metadata:
            worker._utility_rebuild_handler = self._process_utility_rebuild
        return worker

    @_serialize_lazy_initialization("_outbox_thread")
    def _start_outbox_worker(self):
        """Start OutboxWorker background thread (once, idempotent)."""
        if self._outbox_thread is not None or self._outbox_stop.is_set():
            return
        if int(getattr(self._cfg, "index_workers", 1)) <= 0:
            logger.info("OutboxWorker disabled by index.workers=%s", self._cfg.index_workers)
            return
        if not _HAS_AGFS and not _HAS_SQL:
            logger.info("OutboxWorker skipped: no storage backend available")
            return
        try:
            fs = self._get_context_fs()
            if fs is None:
                return
            outbox_store = self._get_worker_outbox_store(fs)
            if outbox_store is None:
                return

            worker = self._create_outbox_worker(fs)

            if self._admission is not None:
                worker.run_once = self._admission.wrap(worker.run_once, write=True)
                if getattr(fs, "dreaming_enabled", False) is True:
                    worker.sweep_dreaming = self._admission.wrap(worker.sweep_dreaming, write=True)

            # SQL backend: use notify-based listener for real-time processing
            if self._supports_batch_claim(outbox_store):
                from index.sql_notify_listener import SQLNotifyListener

                def sweep_dreaming():
                    worker.sweep_dreaming(self._extraction_recovery_account_ids())

                worker_id = f"sql-listener-{uuid4().hex[:8]}"
                listener = SQLNotifyListener(
                    outbox_store=outbox_store,
                    worker=worker,
                    worker_id=worker_id,
                    maintenance=sweep_dreaming if getattr(fs, "dreaming_enabled", False) is True else None,
                )
                self._outbox_listener = listener
                self._outbox_thread = threading.Thread(
                    target=listener.run_forever,
                    daemon=True,
                    name="outbox-listener",
                )
                self._outbox_thread.start()
                logger.info("OutboxWorker SQL listener thread launched")
                return

            def _outbox_loop():
                logger.info("OutboxWorker thread started (idle polling every 5s)")
                refresh_accounts = True
                account_ids = [self._default_account_id]
                while not self._outbox_stop.is_set():
                    wait_seconds = 5
                    if refresh_accounts or self._outbox_wakeup.is_set():
                        self._outbox_wakeup.clear()
                        refresh_accounts = False
                        try:
                            account_ids = self._outbox_poll_accounts(outbox_store)
                        except Exception as exc:
                            logger.warning("Failed to list accounts for outbox scan: %s", exc)
                            if not self._use_sql_metadata:
                                # Never project AGFS events using the default or a stale account list.
                                refresh_accounts = True
                                if not self._outbox_stop.is_set():
                                    self._outbox_wakeup.wait(wait_seconds)
                                continue
                    try:
                        if getattr(fs, "dreaming_enabled", False) is True:
                            worker.sweep_dreaming(account_ids)
                        stats = worker.run_once(
                            outbox_store=outbox_store,
                            account_ids=account_ids,
                        )
                        progressed = any(stats.get(key, 0) > 0 for key in (
                            "succeeded", "edge_projections",
                        ))
                        failed = any(stats.get(key, 0) > 0 for key in (
                            "failed", "edge_projection_failures", "moved_to_dlq",
                        ))
                        # Drain further work after progress; wait when idle or backing off.
                        if progressed and not failed:
                            if not self._use_sql_metadata and self._cfg.role_control_enabled:
                                refresh_accounts = True
                            continue
                        future_delay = getattr(outbox_store, "future_pending_delay", None)
                        if not failed and callable(future_delay):
                            delay = future_delay(account_ids)
                            if delay is not None and delay > 0:
                                wait_seconds = min(wait_seconds, delay)
                    except Exception as exc:
                        logger.warning("OutboxWorker poll error: %s", exc)
                    if not self._outbox_stop.is_set():
                        self._outbox_wakeup.wait(wait_seconds)
                    refresh_accounts = True

            self._outbox_thread = threading.Thread(
                target=_outbox_loop, daemon=True, name="outbox-worker"
            )
            self._outbox_thread.start()
            logger.info("OutboxWorker background thread launched")
        except Exception as exc:
            logger.warning("Failed to start OutboxWorker: %s", exc, exc_info=True)

    def _wake_agent_projection(self, account_id: str):
        if self._cfg.index_workers <= 0:
            self._async_drain(account_id=account_id)
            return
        self._outbox_wakeup.set()

    def _async_drain(self, account_id: str | None = None):
        """Background thread wrapper for outbox drain with logging."""
        try:
            drain_stats = self.drain_outbox_sync(account_id=account_id)
            logger.info(
                "outbox_drain processed=%d succeeded=%d failed=%d",
                drain_stats.get("processed", 0),
                drain_stats.get("succeeded", 0),
                drain_stats.get("failed", 0),
            )
        except Exception as exc:
            logger.error("outbox_drain failed in background: %s", exc, exc_info=True)

    def drain_outbox_sync(self, account_id: str | None = None) -> dict:
        """Synchronously process pending OutboxEvents: embed → upsert to vector index.

        In subprocess mode the background OutboxWorker thread dies with the process,
        so we must drain inline before returning to ensure data is indexed.
        ChromaDB persists to disk, so the next subprocess call will find the data.
        """
        if not _HAS_AGFS and not _HAS_SQL:
            return {"processed": 0, "succeeded": 0, "failed": 0, "skipped": 0}
        try:
            from fs.sql_adapter.session_mutation import active_session_guard
            guard = active_session_guard()
            if guard is not None:
                guard.ensure_owned()
                if account_id is not None and account_id != guard.ctx.account_id:
                    guard.poison("projection request changed its mutation account")
                    guard.check_active()
                guard.post_commit_drain = True
                return {"processed": 0, "succeeded": 0, "failed": 0, "deferred": True}
            fs = self._get_context_fs()
            if fs is None:
                return {"processed": 0, "succeeded": 0, "failed": 0, "skipped": 0}
            outbox_store = self._get_worker_outbox_store(fs)
            if outbox_store is None:
                return {"processed": 0, "succeeded": 0, "failed": 0, "skipped": 0}

            worker = self._create_outbox_worker(fs)

            account_ids = []
            if self._graph_enabled():
                account_ids = [account_id or self._default_account_id]
            if not self._supports_batch_claim(outbox_store):
                effective_account_id = account_id or self._default_account_id
                account_ids = [effective_account_id]

            targeted = {}
            references = current_outbox_events(account_id)
            if references is not None and callable(getattr(type(outbox_store), "list_pending_events", None)):
                targeted["pending_events"] = outbox_store.list_pending_events(references)
            stats = worker.run_once(
                outbox_store=outbox_store,
                account_ids=account_ids,
                **targeted,
            )
            logger.info("drain_outbox_sync: %s", stats)
            return stats
        except Exception as exc:
            logger.warning("drain_outbox_sync failed: %s", exc)
            return {"processed": 0, "succeeded": 0, "failed": 1, "error": str(exc)}

    def shutdown(self, join_timeout: float = 1.0, *, checkpoint_sessions=False) -> bool:
        """Drain workers before closing resources owned by this process."""
        with self._shutdown_lock:
            deadline = monotonic() + join_timeout

            def remaining():
                return max(0, deadline - monotonic())

            if not self._drain_service_resources(remaining):
                return False
            if checkpoint_sessions:
                self._checkpoint_sessions_for_maintenance()
            return self._shutdown_resources(remaining)

    def _drain_service_resources(self, remaining) -> bool:
        if self._tenant_purge_service is not None:
            if not self._tenant_purge_service.close(timeout=remaining()):
                return False
            self._tenant_purge_service = None
        # Scene jobs can still use the outbox and provider clients while stopping.
        if self._scene_manager is not None and not self._scene_manager.stop(timeout=remaining()):
            return False
        with self._init_lock:
            self._outbox_stop.set()
            self._outbox_wakeup.set()
        if self._space_worker is not None:
            if not self._space_worker.stop(timeout=remaining()):
                return False
            self._space_worker = None
        if self._extraction_retry.close(remaining()) is False:
            return False
        if self.stop_skill_sedimentation(timeout=remaining()) is False:
            return False
        if self._outbox_listener is not None:
            self._outbox_listener.stop()
        thread = self._outbox_thread
        if thread is not None and thread.is_alive():
            if thread is not threading.current_thread():
                thread.join(timeout=remaining())
            if thread.is_alive():
                return False
        scene_index = getattr(self._scene_source, 'candidate_index', None)
        if scene_index is not None and not scene_index.close(timeout=remaining()):
            return False
        if self._code_workspace_sync_service is not None and not self._code_workspace_sync_service.pause(remaining()):
            return False
        if self._lexical_backfill is not None and not self._lexical_backfill.close(timeout=remaining()):
            return False
        if self._tool_result_io_runner is not None and not self._tool_result_io_runner.wait_idle(remaining()):
            return False
        if self._space_content_store is not None and not self._space_content_store.close(timeout=remaining()):
            return False
        if not self._stop_billing(remaining()):
            return False
        return self._agfs_fts is None or self._agfs_fts.close(remaining())

    def _discard_account_sessions(self, account_id):
        with self._init_lock:
            if account_id == self._default_account_id:
                self._session_mgr = None
            else:
                self._tenant_session_managers.pop(account_id, None)

    def _checkpoint_account_sessions(self, account_id):
        from fs.sql_adapter.session_mutation import SessionMutationLostError
        from fs.sql_adapter.tenant_fence import InactiveAccountError

        manager = (self._session_mgr if account_id == self._default_account_id
                   else self._tenant_session_managers.get(account_id))
        if manager is None:
            return
        keys = self.get_key_manager() if self._cfg.role_control_enabled else None
        account = keys.get_account(account_id) if keys is not None else None
        try:
            if account is None or account.get("status", "active") == "active":
                fallback = RequestContext(account_id, self._default_user_id,
                                          self._default_agent_id, '', 'migration', Role.ROOT)
                manager.checkpoint_for_maintenance(fallback, self._session_mutation_scope)
                return
        except (InactiveAccountError, SessionMutationLostError):
            account = keys.get_account(account_id) if keys is not None else None
            if account is None or account.get("status", "active") == "active":
                raise
        self._discard_account_sessions(account_id)

    def _checkpoint_sessions_for_maintenance(self):
        for account_id in (self._default_account_id, *self._tenant_session_managers):
            self._checkpoint_account_sessions(account_id)

    def _close_retrieval_resources(self, remaining, *, for_migration=False):
        has_projection = self._lexical_index is not None and self._projection_index is not None
        try:
            if has_projection and not self._projection_index.close(timeout=remaining()):
                return False
            if for_migration or not has_projection:
                vector = self._vector_index
                release = getattr(vector, 'release_for_migration', None) if for_migration else None
                close = release or getattr(vector, 'close', None)
                if callable(close) and close() is False:
                    return False
        except Exception as exc:
            logger.warning("Failed to close retrieval resources: %s", exc)
            return False
        return True

    def _shutdown_resources(self, remaining) -> bool:
        if not self._close_retrieval_resources(remaining):
            return False
        if self._lexical_index is not None and self._projection_index is not None:
            self._projection_index = None
            self._lexical_index = None
            self._lexical_backfill = None
            self._vector_index = None
        elif callable(getattr(self._vector_index, 'close', None)):
            self._projection_index = None
            self._vector_index = None
        self._space_content_store = None
        with self._init_lock:
            if self._sql_pool is not None:
                self._sql_pool.close_all()
            if self._sql_worker_pool is not None:
                self._sql_worker_pool.close_all()
            self._outbox_listener = None
            self._outbox_thread = None
            self._outbox_stop.clear()
            self._outbox_wakeup.clear()
        return True


    @_serialize_lazy_initialization("_decision_client")
    def get_decision_client(self):
        """One optional protocol client for retrieval reranking and extraction selection."""
        config = getattr(self._cfg, "decision", None)
        if config is None:
            return None
        if self._decision_client is None:
            from providers.decision import JevDecisionClient
            self._decision_client = self._bind_model_usage(JevDecisionClient(config))
        return self._decision_client

    def _decision_rerank_configured(self) -> bool:
        """Whether static configuration permits decision rerank before query-vector lookup."""
        config = self._cfg.decision
        if not self._cfg.retrieval_decision_rerank_enabled or config is None:
            return False
        if not config.supports_retrieval_capacity():
            return True
        return not (
            self._graph_enabled()
            or self._agfs_retrieval_enabled
            or (self._cfg.retrieval_hybrid_enabled and self._cfg.retrieval_semantic_weight <= 0)
        )

    def _fatal_read_errors(self) -> tuple[type[BaseException], ...]:
        return FATAL_READ_ERRORS if self._decision_rerank_configured() else ()

    def _decision_rerank_ready(self, *, query_vector_available: bool) -> bool:
        """Whether decision rerank should run given actual query-vector availability."""
        if not self._decision_rerank_configured():
            return False
        return not (self._cfg.decision.supports_retrieval_capacity() and not query_vector_available)

    def _rerank_decision_evidence(self, query, working_set, *, query_vector_available=False):
        if not self._decision_rerank_ready(query_vector_available=query_vector_available):
            return working_set, None
        client = self.get_decision_client()
        if client is None:
            return working_set, None
        from retrieval.decision_reranker import rerank_evidence
        return rerank_evidence(query, working_set, client)

    @_serialize_lazy_initialization("_llm")
    def get_llm(self):
        if self._llm is None:
            cfg = self._provider_cfg
            if cfg.provider == "mock" and cfg.openai_api_key:
                cfg = ProviderConfig(
                    provider="openai",
                    openai_api_key=cfg.openai_api_key,
                    openai_base_url=cfg.openai_base_url,
                    openai_llm_model=cfg.openai_llm_model,
                    llm_temperature=cfg.llm_temperature,
                    llm_max_tokens=cfg.llm_max_tokens,
                    llm_request_timeout_seconds=cfg.llm_request_timeout_seconds,
                    llm_json_mode=cfg.llm_json_mode,
                    llm_reasoning_effort=cfg.llm_reasoning_effort,
                    llm_is_reasoning_model=cfg.llm_is_reasoning_model,
                    llm_extra_body=dict(cfg.llm_extra_body),
                )
            if cfg.provider == "mock":
                from providers.llm import MockLLM
                llm = MockLLM()
            else:
                openai_llm_cls, _ = get_openai_llm()
                llm = openai_llm_cls(
                    api_key=cfg.effective_openai_api_key(),
                    base_url=cfg.openai_base_url,
                    model=cfg.openai_llm_model,
                    temperature=cfg.llm_temperature,
                    max_tokens=cfg.llm_max_tokens,
                    request_timeout_seconds=cfg.llm_request_timeout_seconds,
                    json_mode=cfg.llm_json_mode,
                    reasoning_effort=cfg.llm_reasoning_effort,
                    is_reasoning_model=cfg.llm_is_reasoning_model,
                    extra_body=cfg.llm_extra_body,
                )
            self._llm = self._bind_model_usage(llm)
            logger.info("LLM ready: %s", type(self._llm).__name__)
        return self._llm

    @_serialize_lazy_initialization("_scene_manager")
    def _ensure_scene_runtime(self):
        if not self._cfg.scene_enabled or self._scene_manager is not None:
            return
        with self._init_lock:
            if self._scene_manager is not None:
                return
            from scene.adapters import CanonicalSceneAdapter
            from scene.config import SceneConfig
            from scene.decision import SceneDecisionEngine
            from scene.manager import SceneMemoryManager
            from scene.retrieval import SceneRanker
            from scene.service import SceneService
            from scene.sql_store import SQLSceneConfigProvider, SQLSceneJobStore, SQLSceneRepository

            if not self._use_sql:
                raise RuntimeError("scene memory requires a configured durable scene-store adapter")
            pool = self._get_shared_sql_pool()
            config = SceneConfig().merged(self._cfg.scene_options)
            repository = self._guard_storage(SQLSceneRepository(pool))
            provider = self._guard_storage(SQLSceneConfigProvider(pool, default=config))
            from providers.lexical_index.factory import create_lexical_index
            from scene.candidate_index import LazySceneIndex, SceneIndexRefresh

            lexical_config = self._scene_lexical_config()
            def create_scene_index():
                return self._guard_storage(create_lexical_index(lexical_config))

            factory = create_scene_index
            if self._admission is not None:
                factory = self._admission.wrap(factory, write=True, backend=True, content=False)
            candidate_index = LazySceneIndex(factory, projection_queue=repository)
            refresh_projection = SceneIndexRefresh(repository, candidate_index)

            def projection_refresh():
                if candidate_index.initialized:
                    refresh_projection()
            try:
                adapter = CanonicalSceneAdapter(
                    repository, self._get_context_fs(), self._get_shared_vector_index(),
                    self._get_shared_embedder(), config=config, config_provider=provider,
                    get_archive_store=self._get_archive_store, candidate_index=candidate_index,
                )
                manager = SceneMemoryManager(
                    self._guard_storage(SQLSceneJobStore(pool)), adapter,
                    SceneDecisionEngine(self.get_llm(), config, evidence_reader=adapter),
                    config=config, config_provider=provider, projection_refresh=projection_refresh,
                )
                scene_service = SceneService(
                    repository, adapter, manager, provider, self._get_shared_embedder(),
                )
                if self._admission is not None:
                    manager.process_next = self._admission.wrap(manager.process_next, write=True)
                if self._cfg.scene_generation_enabled:
                    manager.start()
            except Exception:
                candidate_index.close()
                raise
            self._scene_source = adapter
            self._scene_ranker = SceneRanker(config)
            self._scene_service = scene_service
            self._scene_manager = manager

    def get_scene_service(self):
        self._ensure_scene_runtime()
        if self._scene_service is None:
            raise RuntimeError("scene memory is disabled")
        return self._scene_service

    def _scene_projection_changed(self, event, ctx):
        if not self._cfg.scene_enabled or not self._cfg.scene_generation_enabled:
            return
        from urllib.parse import urlsplit

        from core.errors import NodeNotFoundError

        parsed = urlsplit(event.uri)
        parts = parsed.path.strip("/").split("/")
        if len(parts) < 4 or parts[0] not in {"users", "agents"} or parts[2] != "memories":
            return
        self._ensure_scene_runtime()
        owner = f"{parts[0][:-1]}:{parts[1]}"
        tokens = 0
        try:
            node = self._get_context_fs().read_node(event.uri, ctx)
            if node.context_type != "MEMORY" or node.metadata.get("node_type") == "directory":
                return
            tokens = max(1, (len(node.content or node.abstract) + 3) // 4)
        except NodeNotFoundError:
            if event.event_type == "UPSERT_CONTEXT":
                return
        self._scene_manager.after_memory_write(
            parsed.netloc, owner, [event.uri], token_count=tokens,
            force=event.event_type in {"ARCHIVE_CONTEXT", "DELETE_CONTEXT"},
            notice_id=event.event_id,
        )

    @_serialize_lazy_initialization("_write_api")
    def get_write_api(self):
        if self._write_api is None:
            self._write_api = self._create_write_api(self._cfg.extraction_mode, self._cfg.extraction_engine)
            if self._write_api is not None:
                self._start_outbox_worker()
        return self._write_api

    def _write_api_for_journal(self, api, journal):
        from service.api import MemoryWriteAPI

        if not isinstance(api, MemoryWriteAPI):
            return api
        frozen = frozen_extraction_config(journal.batch)
        if frozen["engine"] != "llm":
            return api
        default_mode = "eager" if api._extraction_mode == "fast" else api._extraction_mode
        mode = frozen.get("mode", default_mode)
        if mode == api._extraction_mode and (mode != "fast" or api._fast_extraction):
            return api
        with self._init_lock:
            key = (mode, "llm")
            writer = self._journal_write_apis.get(key)
            if writer is None:
                writer = self._create_write_api(mode, "llm")
                if writer is None:
                    raise RecoveryPersistenceError("frozen extraction writer is unavailable")
                for context_writer in (writer._writer, writer._session_writer):
                    context_writer._uri_locks = api._writer._uri_locks
                    context_writer._uri_locks_guard = api._writer._uri_locks_guard
                self._journal_write_apis[key] = writer
        return writer

    def _create_write_api(self, extraction_mode, extraction_engine):
        fs = self._get_context_fs()
        if fs is None:
            return None
        outbox = self._get_outbox_store(fs)
        if outbox is None:
            return None
        # Create SchemaRegistry for dynamic tool generation
        schema_registry = None
        try:
            from extraction.schemas.registry import SchemaRegistry
            schema_registry = SchemaRegistry()
            if self._cfg.agent_memory_enabled:
                for category in ("case", "tool", "skill"):
                    schema_registry.register(replace(schema_registry.get(category), enabled=False))
            if self._cfg.skill_sedimentation_enabled:
                schema_registry.unregister("skill")
            logger.info("SchemaRegistry initialized for dynamic tool generation")
        except Exception as exc:
            logger.warning("SchemaRegistry initialization failed; write API unavailable: %s", exc)
            return None

        # Create URIResolver for prefetch
        uri_resolver = None
        try:
            from core.uri_resolver import URIResolver
            if schema_registry:
                uri_resolver = URIResolver(schema_registry)
                logger.info("URIResolver initialized for prefetch")
        except Exception as exc:
            logger.warning("URIResolver initialization failed, prefetch disabled: %s", exc)

        vector_index = None
        embedder = None
        if not self._agfs_retrieval_enabled:
            vector_index = self._get_shared_vector_index()
            embedder = self._get_shared_embedder()
            self._ensure_scene_runtime()

        graph_kwargs = {}
        if self._graph_enabled():
            from retrieval.authorized_vector_search import AuthorizedVectorSearch
            from service.relation_candidate_service import RelationCandidateService
            graph_kwargs = dict(graph_enabled=True,relation_store=self._get_relation_store(),
                relation_candidate_service=RelationCandidateService(AuthorizedVectorSearch(
                    vector_index,embedder,ContextReader(fs=fs,storage_backend=self._cfg.storage_backend))))

        write_api = MemoryWriteAPI(
            decision_client=(self.get_decision_client() if self._cfg.decision_tool_selection_enabled else None),
            fs=fs,
            llm=self.get_llm(),
            outbox_store=outbox,
            schema_registry=schema_registry,
            vector_index=vector_index,
            embedder=embedder,
            uri_resolver=uri_resolver,
            internal_tool_usage_tracker=self._internal_tool_usage,
            extraction_mode=extraction_mode,
            extraction_engine=extraction_engine,
            deterministic_config=self._cfg.deterministic_config(),
            source_occurrence_reconciliation_enabled=self._cfg.source_occurrence_reconciliation_enabled,
            card_format_enabled=self._cfg.card_format_enabled,
            dual_pass_enabled=self._cfg.dual_pass_enabled,
            node_processing_enabled=self._cfg.node_processing_enabled,
            directory_summary_enabled=self._cfg.directory_summary_enabled,
            **graph_kwargs,
        )
        logger.info("WriteAPI ready (backend=%s, extraction_mode=%s)", self._cfg.storage_backend, extraction_mode)
        return write_api
    def read_dreaming_memory(self, params: dict) -> dict:
        """Read authorized atomic facts valid at the requested point in time."""
        from commit.dreaming_facts import timestamp, visible_facts
        from service.evidence_lifecycle import ensure_sources_active

        ctx = params.get("_ctx") or self.build_context(params)
        uri, when = params.get("uri"), timestamp(params.get("as_of"))
        if not isinstance(uri, str) or not uri or when is None:
            raise ValueError("Memory URI and ISO as_of are required")
        fs = self._get_context_fs()
        node = ensure_sources_active(fs.read_node(uri, ctx), fs, ctx)
        facts = visible_facts(node, when)
        return {"uri": node.uri, "version": node.metadata["version"], "as_of": when.isoformat(),
                "facts": facts}

    def restore_dreaming_memory(self, params: dict) -> dict:
        """Queue restoration of a retired memory in the requesting owner's space."""
        from datetime import UTC, datetime

        from commit.dreaming import eligible, maintenance_event
        from core.dreaming_evidence import node_created_at

        ctx = params.get("_ctx") or self.build_context(params)
        fs = self._get_context_fs()
        if getattr(fs, "dreaming_enabled", False) is not True:
            raise ValueError("Dreaming is disabled")
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            raise ValueError("Memory URI is required")
        node = fs.read_node(uri, ctx)
        if node.owner_space not in {ctx.user_space_name(), ctx.agent_space_name()} or not eligible(node):
            raise AuthorizationError("Memory restoration requires the node's owner space")
        lifecycle = node.metadata.get("dreaming_review", {}).get("lifecycle", {})
        if lifecycle.get("eligibility") != "retired":
            return {"uri": uri, "status": "active"}
        event = maintenance_event(uri, node.metadata["version"], day=datetime.now(UTC).date(),
                                  restore=True, created_at=node_created_at(node.metadata))
        self._get_outbox_store(fs).register_once(event, ctx)
        self._start_outbox_worker()
        return {"uri": uri, "event_id": event.event_id, "status": "queued"}

    def forget_memory(
        self,
        uri: str,
        ctx: RequestContext,
        *,
        external_uri: str | None = None,
        reason: str | None = None,
        client_request_id: str | None = None,
    ) -> dict:
        """Forget a single memory via soft archive and index outbox sync."""

        fs = self._get_context_fs()
        if fs is None:
            raise RuntimeError("ContextFS unavailable for forget_memory")

        node = fs.read_node(uri, ctx)
        stored_uri = node.uri
        if node.category == "profile" or stored_uri.rstrip("/").endswith("/memories/profile"):
            raise AuthorizationError("profile memory cannot be forgotten via MCP")

        role = ctx.role if isinstance(ctx.role, Role) else Role(ctx.role)
        agent_scoped = node.owner_space == ctx.agent_space_name() or "/agents/" in stored_uri
        if agent_scoped and role not in (Role.ADMIN, Role.ROOT):
            raise AuthorizationError("agent-scoped memory forget requires ADMIN or ROOT")

        original_node = deepcopy(node)
        fs.archive_node(stored_uri, ctx)

        outbox_event_id = None
        outbox = self._get_outbox_store(fs)
        if outbox is not None:
            try:
                if original_node.metadata.get("agent_memory_version") == 1:
                    from index.index_record_builder import agent_memory_index_ids
                    event = outbox.register_archive(
                        stored_uri, ctx, record_ids=agent_memory_index_ids(original_node),
                    )
                else:
                    event = outbox.register_archive(stored_uri, ctx)
                outbox_event_id = getattr(event, "event_id", None)
            except Exception:
                try:
                    fs.write_node(original_node, ctx)
                except Exception as rollback_exc:
                    logger.error(
                        "forget_memory rollback failed after outbox registration error uri=%s: %s",
                        stored_uri,
                        rollback_exc,
                        exc_info=True,
                    )
                raise

        self.get_audit_service().record(
            ctx.account_id,
            actor=ctx.user_id,
            target=external_uri or stored_uri,
            action="mcp.delete_memory",
            result="success",
            trace_id=ctx.trace_id,
            details={
                "mode": "archive",
                "internal_uri": stored_uri,
                "external_uri": external_uri,
                "category": node.category,
                "owner_space": node.owner_space,
                "role": str(ctx.role),
                "agent_id": ctx.agent_id,
                "session_id": ctx.session_id,
                "reason": reason,
                "client_request_id": client_request_id,
                "outbox_event_id": outbox_event_id,
            },
        )

        return {
            "ok": True,
            "deleted": True,
            "mode": "archive",
            "uri": external_uri or uri,
            "category": node.category,
            "outbox_event_id": outbox_event_id,
        }

    def _retrieve_message_evidence(self, query, ctx, *, top_k=15, diagnostics=None):
        if getattr(self._cfg, "evidence_enabled", False) is not True:
            if diagnostics is not None:
                diagnostics["retrieval"] = "disabled"
            return None
        from service.evidence_service import EvidenceService

        query = sanitize_query(query)
        if not query:
            if diagnostics is not None:
                diagnostics["retrieval"] = "empty_query"
            return None
        try:
            return EvidenceService(self._get_context_fs()).search(
                query[:4000], ctx, top_k=min(50, top_k), use_memories=True, use_events=True, use_time=True,
            )
        except (AccessDeniedError, PermissionError):
            raise
        except Exception as exc:
            if diagnostics is not None:
                diagnostics["retrieval"] = "failed"
                diagnostics["error"] = exc
            logger.warning("Message evidence retrieval failed (%s)", type(exc).__name__)
            return None

    @_serialize_lazy_initialization("_read_api")
    def get_read_api(self, *, start_outbox_worker: bool = True):
        """Return the shared read API without forcing worker startup for code reads."""
        if self._read_api is None and self._agfs_retrieval_enabled:
            from retrieval.agfs_retriever import AGFSRetrieval

            fs = self._get_context_fs()
            if fs is None:
                raise RuntimeError("AGFS storage is unavailable")
            cfg = RetrievalConfig(
                include_agent_memories=self._cfg.agent_memory_enabled,
                max_top_k=self._cfg.retrieval_max_top_k,
                default_top_k=self._cfg.retrieval_default_top_k,
                lexical_top_k=self._cfg.retrieval_lexical_top_k,
                feedback_observation_enabled=getattr(self._cfg, "feedback_observation_enabled", False) is True,
            )
            lexical_backfill = self._get_lexical_backfill()
            pipeline = AGFSRetrieval(
                fs, cfg, fts_enabled=self._cfg.retrieval_uses_agfs_fts,
                fts_ranker=self._cfg.retrieval_agfs_fts_ranker,
                lexical_index=self._lexical_index, lexical_backfill=lexical_backfill,
                access_tracker=(self._dreaming_access if getattr(fs, "dreaming_enabled", False)
                                is True else None),
            )
            read_api = ReadAPI(
                pipeline=pipeline,
                read_service=ContextReader(fs=fs, storage_backend="agfs"),
                config=cfg,
                message_evidence_provider=self._retrieve_message_evidence,
            )
            self._agfs_fts = pipeline.fts
            self._read_api = read_api
            logger.info("ReadAPI ready: AGFS file retrieval")
        if self._read_api is None:
            embedder = self._get_shared_embedder()
            vector_index = self._get_shared_vector_index()
            self._ensure_scene_runtime()

            cfg = RetrievalConfig(
                include_agent_memories=self._cfg.agent_memory_enabled,
                expand_hierarchy=getattr(self._cfg, "retrieval_expand_hierarchy", True),
                max_top_k=getattr(self._cfg, "retrieval_max_top_k", 50),
                default_top_k=getattr(self._cfg, "retrieval_default_top_k", 10),
                global_search_topk=getattr(self._cfg, "retrieval_global_search_topk", 30),
                candidate_pool_enabled=getattr(self._cfg, "retrieval_candidate_pool_enabled", False),
                candidate_pool_multiplier=getattr(self._cfg, "retrieval_candidate_pool_multiplier", 3),
                min_candidate_pool_size=getattr(self._cfg, "retrieval_min_candidate_pool_size", 15),
                result_ranker_strategy=getattr(self._cfg, "retrieval_result_ranker_strategy", "semantic"),
                global_result_rerank_enabled=getattr(
                    self._cfg, "retrieval_global_result_rerank_enabled", False,
                ),
                owner_scope_filter_enabled=(
                    self._cfg.shared_spaces_enabled
                    or self._cfg.vector_db_type.strip().casefold() == "opengauss"
                    or getattr(self._cfg, "retrieval_owner_scope_filter_enabled", False)
                ),
                hybrid_enabled=getattr(self._cfg, "retrieval_hybrid_enabled", False),
                vector_top_k=getattr(self._cfg, "retrieval_vector_top_k", 100),
                lexical_top_k=getattr(self._cfg, "retrieval_lexical_top_k", 50),
                rrf_k=getattr(self._cfg, "retrieval_rrf_k", 60),
                semantic_weight=getattr(self._cfg, "retrieval_semantic_weight", 1.0),
                lexical_weight=getattr(self._cfg, "retrieval_lexical_weight", 1.0),
                enable_graph_expansion=self._graph_enabled() and self._cfg.enable_graph_expansion,
                feedback_observation_enabled=getattr(self._cfg, "feedback_observation_enabled", False) is True,
                graph_expand_top_k=getattr(self._cfg,"graph_expand_top_k",5),
                graph_expand_limit=getattr(self._cfg,"graph_expand_limit",3),
                graph_min_weight=getattr(self._cfg,"graph_min_weight",0.0),
                graph_edge_similarity_threshold=getattr(self._cfg,"graph_edge_similarity_threshold",0.35),
                graph_supplement_enabled=getattr(self._cfg,"graph_supplement_enabled",True),
            )

            # Create relation_store
            relation_store = None
            try:
                relation_store = self._get_relation_store()
            except Exception:
                pass

            # Both URI reads and search hydration need the same canonical reader.
            fs = self._get_context_fs()
            if fs is None:
                raise RuntimeError("ContextFS unavailable for read_memory")
            context_reader = ContextReader(fs=fs, storage_backend=self._cfg.storage_backend)

            lexical_backfill = None
            if cfg.hybrid_enabled:
                if self._lexical_index is None:
                    raise RuntimeError(
                        "hybrid retrieval requires canonical storage and lexical index"
                    )
                lexical_backfill = self._get_lexical_backfill()

            graph_kwargs = {}
            if cfg.enable_graph_expansion:
                if relation_store is None:
                    raise RuntimeError("Graph retrieval requires canonical relation storage and reader")
                from retrieval.graph_retriever import OneHopRetriever
                from retrieval.graph_supplement import GraphSupplement
                from service.graph_service import GraphService
                graph = GraphService(None,relation_reader=relation_store)
                profile = self._graph_profile()
                graph_kwargs = dict(graph_retriever=OneHopRetriever(graph,
                    dict(edges_per_node=cfg.graph_expand_limit,expansion_limit=cfg.graph_expand_top_k,min_weight=cfg.graph_min_weight,
                         edge_similarity_threshold=cfg.graph_edge_similarity_threshold),
                    embedder=embedder,embedding_profile=profile),
                    graph_supplement=GraphSupplement(graph,context_reader,vector_index,embedder,profile))

            pipeline = RetrievalPipeline(
                bind_joined_read=getattr(getattr(self, "_admission", None), "bind_joined_read", None),
                planner=QueryPlanner(cfg),
                seed_retriever=SeedRetriever(
                    vector_index,
                    embedder,
                    cfg,
                    self._lexical_index if cfg.hybrid_enabled else None,
                    lexical_backfill,
                    allow_lexical_warming=self._cfg.storage_backend == "agfs",
                ),
                hierarchical_searcher=HierarchicalSearcher(vector_index, cfg),
                assembly=ResultRanker(cfg, relation_store=relation_store),
                config=cfg,
                context_reader=context_reader,
                access_tracker=(self._dreaming_access if getattr(fs, "dreaming_enabled", False)
                                is True else None),
                **graph_kwargs,
                scene_ranker=self._scene_ranker,
                scene_source=self._scene_source,
                scene_enabled=self._cfg.scene_retrieval_enabled,
            )

            self._read_api = ReadAPI(
                pipeline=pipeline,
                read_service=context_reader,
                config=cfg,
                message_evidence_provider=self._retrieve_message_evidence,
            )
            logger.info(
                "ReadAPI ready: embedder=%s, index=%s, backend=%s",
                type(embedder).__name__,
                type(vector_index).__name__,
                self._cfg.storage_backend,
            )
        if start_outbox_worker:
            # Ordinary reads retain their existing lazy worker startup.  The
            # active code branch is read-only and requests passive construction.
            self._start_outbox_worker()
        return self._read_api

    @_serialize_lazy_initialization("_code_retrieval_service")
    def _get_code_retrieval_service(self) -> CodeRetrievalService:
        if self._code_retrieval_service is None:
            # The disabled public contract is dependency-free.  Construct only
            # the lightweight canonical service so it can return its explicit
            # disabled outcome; do not initialize ContextFS, ReadAPI, vector,
            # BM25, relation, workspace, or embedding providers first.
            if not bool(getattr(self._cfg, "code_retrieval_enabled", False)):
                self._code_retrieval_service = CodeRetrievalService(config=self._cfg)
                return self._code_retrieval_service
            if getattr(self._cfg, "code_retrieval_mode", "full") == "candidate_local":
                self._code_retrieval_service = CodeRetrievalService(
                    config=self._cfg,
                    workspace_resolver=CodeWorkspaceRegistryResolver(
                        self.get_control_plane_store(),
                        config=self._cfg,
                    ),
                    candidate_embedder=self._get_candidate_code_embedder(),
                )
                return self._code_retrieval_service
            context_fs = self._get_context_fs()
            if context_fs is None:
                raise RuntimeError("ContextFS unavailable for code retrieval")
            relation_store = None
            try:
                relation_store = self._get_relation_store()
            except Exception:
                logger.debug("RelationStore unavailable for active code graph", exc_info=True)
            self._code_retrieval_service = CodeRetrievalService(
                context_fs=context_fs,
                read_api=self.get_read_api(start_outbox_worker=False),
                bm25_index=self._get_shared_bm25_index(),
                config=self._cfg,
                relation_store=relation_store,
            )
        return self._code_retrieval_service

    def search_code_active(
        self,
        request: ActiveCodeSearchRequest,
        ctx: RequestContext,
    ) -> ActiveCodeSearchOutcome:
        """Delegate the typed active code contract to the canonical service."""

        with request_usage_scope(ctx), billing_scope(ctx, stage="code_search"):
            if getattr(self._cfg, "code_retrieval_enabled", False):
                _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_SEARCH)
            outcome = self._get_code_retrieval_service().search_active(request, ctx)
            if outcome.status in {"ok", "zero_result"} or (outcome.status == "partial_failure" and outcome.evidence):
                _service_billing_record(
                    self, meter_key=MeterKey.OP_MEMORY_SEARCH, stage="code_search", ctx=ctx, input_units=1,
                )
            return outcome

    # Alias for downstream adapters that use the service-level verb.
    def search_active(
        self,
        request: ActiveCodeSearchRequest,
        ctx: RequestContext,
    ) -> ActiveCodeSearchOutcome:
        return self.search_code_active(request, ctx)

    @staticmethod
    def _active_code_search_request(params: Mapping[str, Any]) -> ActiveCodeSearchRequest:
        """Turn an adapter DTO into the typed canonical active-search request."""

        query = params.get("query")
        if not isinstance(query, str):
            raise ValueError("query must not be empty")
        if not query.strip():
            raise ValueError("query must not be empty")

        raw_scope = params.get("scope")
        if raw_scope is None:
            scope = CodeSearchScope()
        elif isinstance(raw_scope, CodeSearchScope):
            scope = raw_scope
        elif isinstance(raw_scope, Mapping):
            try:
                scope = CodeSearchScope(**dict(raw_scope))
            except TypeError as exc:
                raise ValueError("scope contains unsupported fields") from exc
        else:
            raise ValueError("scope must be a mapping")

        raw_budget = params.get("budget")
        if raw_budget is None:
            budget = CodeSearchBudget()
        elif isinstance(raw_budget, CodeSearchBudget):
            budget = raw_budget
        elif isinstance(raw_budget, Mapping):
            try:
                budget = CodeSearchBudget(**dict(raw_budget))
            except TypeError as exc:
                raise ValueError("budget contains unsupported fields") from exc
        else:
            raise ValueError("budget must be a mapping")
        return ActiveCodeSearchRequest(query=query, scope=scope, budget=budget)

    def search_code_resources(self, params: dict[str, Any]) -> dict[str, Any]:
        """Map a public request onto the canonical active-code service.

        The request carries only retrieval DTO values.  Account identity always
        comes from the authenticated request context rather than request data.
        """

        ctx = params.get("_ctx") or self.build_context(params)
        request = self._active_code_search_request(params)
        return _public_result_mapping(
            self.search_code_active(request, ctx).to_dict(),
            operation="active code search",
        )

    def read_focused_code_snippet(self, params: dict[str, Any]) -> dict[str, Any]:
        """Return one bounded, account-scoped code evidence item by URI."""

        ctx = params.get("_ctx") or self.build_context(params)
        uri = params.get("uri")
        if not isinstance(uri, str):
            raise ValueError("uri must be an exact account-local code URI")
        max_chars = params.get("max_chars")
        if max_chars is not None and (
            isinstance(max_chars, bool) or not isinstance(max_chars, int)
        ):
            raise ValueError("max_chars must be a positive integer")
        with request_usage_scope(ctx), billing_scope(ctx, stage="code_snippet"):
            if (getattr(self._cfg, "code_retrieval_enabled", False)
                    and getattr(self._cfg, "code_retrieval_mode", "full") != "candidate_local"):
                _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_READ)
            evidence = self._get_code_retrieval_service().read_focused_snippet(uri=uri, ctx=ctx, max_chars=max_chars)
            _service_billing_record(
                self, meter_key=MeterKey.OP_MEMORY_READ, stage="code_snippet", ctx=ctx, input_units=1,
            )
        return _public_result_mapping(
            evidence.to_dict(),
            operation="focused code snippet",
        )

    @_serialize_lazy_initialization("_code_file_edit_service")
    def _get_code_file_edit_service(self) -> CodeFileEditService:
        if self._code_file_edit_service is None:
            self._code_file_edit_service = CodeFileEditService(
                workspace_resolver=CodeWorkspaceRegistryResolver(
                    self.get_control_plane_store(),
                    config=self._cfg,
                ),
                code_retrieval_mode=getattr(self._cfg, "code_retrieval_mode", "full"),
                refresh_code_file=self._refresh_edited_code_file,
                invalidate_cache=self.invalidate_code_retrieval_cache,
            )
        return self._code_file_edit_service

    def _refresh_edited_code_file(
        self,
        *,
        workspace: ResolvedCodeWorkspace,
        relative_path: str,
        ctx: RequestContext,
    ) -> dict[str, Any]:
        """Delegate an edited full-mode path to the canonical lifecycle owner."""

        result = self._get_code_resource_lifecycle_service().refresh(
            path=relative_path,
            workspace_root=str(workspace.physical_root),
            ctx=ctx,
            name=workspace.root_slug,
            language_hint=workspace.language_hints.get(relative_path),
        )
        self._start_outbox_worker()
        return _public_result_mapping(result, operation="edited code resource refresh")

    def edit_code_file(self, params: dict[str, Any]) -> dict[str, Any]:
        """Atomically edit one file in an authenticated registered workspace."""

        ctx = params.get("_ctx") or self.build_context(params)
        result = self._get_code_file_edit_service().edit(
            file_path=params.get("file_path"),
            old_string=params.get("old_string"),
            new_string=params.get("new_string"),
            replace_all=params.get("replace_all", False),
            root_slug=params.get("root_slug"),
            ctx=ctx,
        )
        return _public_result_mapping(result, operation="code file edit")

    @_serialize_lazy_initialization("_code_resource_lifecycle_service")
    def _get_code_resource_lifecycle_service(self) -> CodeResourceLifecycleService:
        if self._code_resource_lifecycle_service is None:
            context_fs = self._get_context_fs()
            if context_fs is None:
                raise RuntimeError("ContextFS unavailable for code resources")
            outbox_store = self._get_outbox_store(context_fs)
            if outbox_store is None:
                raise RuntimeError("Outbox unavailable for code resources")
            self._code_resource_lifecycle_service = CodeResourceLifecycleService(
                context_fs=context_fs,
                outbox_store=outbox_store,
                config=self._cfg,
            )
        return self._code_resource_lifecycle_service

    @_serialize_lazy_initialization("_code_workspace_sync_service")
    def _get_code_workspace_sync_service(self) -> CodeWorkspaceSyncService:
        """Return the internal canonical workspace-sync service lazily."""

        if self._code_workspace_sync_service is None:
            self._code_workspace_sync_service = CodeWorkspaceSyncService(
                control_store=self.get_control_plane_store(),
                lifecycle_service=self._get_code_resource_lifecycle_service(),
                config=self._cfg,
                invalidate_cache=self.invalidate_code_retrieval_cache,
                wake_outbox=self._start_outbox_worker,
                is_index_visible=self._code_workspace_index_visible,
                context_resolver=self._resolve_workspace_sync_context,
            )
            if self._admission is not None:
                sync = self._code_workspace_sync_service
                sync._scheduled_tick = self._admission.wrap(sync._scheduled_tick, write=True)
            if self._cfg.code_sync_enabled:
                self._code_workspace_sync_service.start()
        return self._code_workspace_sync_service

    def register_code_workspace(self, params: dict[str, Any]) -> dict[str, Any]:
        """Register a workspace through the canonical protected registry."""

        ctx = self._require_code_workspace_admin(params)
        path = params.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("workspace path is required")
        result = self._get_code_workspace_sync_service().register(
            path=path,
            ctx=ctx,
            name=params.get("name"),
            trigger_mode=params.get("trigger_mode"),
            watch_enabled=params.get("watch_enabled"),
            reconcile_interval_seconds=params.get("reconcile_interval_seconds"),
            max_files=params.get("max_files"),
            wait_mode=params.get("wait_mode"),
            language_hints=params.get("language_hints"),
        )
        return _public_result_mapping(result, operation="code workspace registration")

    def sync_code_workspace(self, params: dict[str, Any]) -> dict[str, Any]:
        """Run one explicit registered-workspace sync through the core service."""

        ctx = self._require_code_workspace_admin(params)
        root_id = params.get("root_id")
        if not isinstance(root_id, str) or not root_id.strip():
            raise ValueError("root_id is required")
        result = self._get_code_workspace_sync_service().sync(
            root_id=root_id,
            ctx=ctx,
            wait_mode=params.get("wait_mode"),
        )
        return _public_result_mapping(result, operation="code workspace sync")

    def _resolve_workspace_sync_context(self, account_id: str) -> RequestContext:
        """Build the internal account-scoped context used after scheduler restart."""

        if not isinstance(account_id, str) or not account_id:
            raise ValueError("workspace sync account_id is required")
        return RequestContext(
            account_id=account_id,
            user_id=self._default_user_id,
            agent_id=self._default_agent_id,
            session_id="workspace-sync",
            trace_id=f"workspace-sync-{uuid4().hex}",
            role=Role.ROOT,
            visible_owner_spaces=(),
        )

    def _code_workspace_index_visible(self, ctx: RequestContext) -> bool:
        """Fail closed unless the Outbox can prove this account's code index is ready."""

        try:
            context_fs = self._get_context_fs()
            if context_fs is None:
                return False
            outbox_store = self._get_outbox_store(context_fs)
            count_unfinished = getattr(outbox_store, "count_unfinished", None)
            if not callable(count_unfinished):
                return False
            if _HAS_SQL and isinstance(outbox_store, SQLOutboxStore):
                state = count_unfinished(ctx.account_id, exclude_event_types=self._index_exclusions())
            else:
                state = count_unfinished(ctx.account_id)
            if not isinstance(state, Mapping):
                return False
            return (int(state.get("total", -1)) == 0
                    and int(state.get("failed", 0)) == 0)
        except Exception:
            return False

    @staticmethod
    def _code_resource_tags(params: dict) -> list[str]:
        tags = params.get("tags") or []
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            raise ValueError("tags must be a list of strings")
        return tags

    def _require_code_workspace_admin(self, params: Mapping[str, Any]) -> RequestContext:
        """Require an authenticated administrator for server-local workspace authority."""

        auth = self.get_auth_service()
        if not auth.role_control_active():
            raise ControlPlaneDisabledError(
                "Code workspace APIs require enabled role control and configured API keys"
            )
        ctx = params.get("_ctx")
        if not isinstance(ctx, RequestContext):
            raise AuthorizationError("authenticated context required")
        auth.require_role(ctx, Role.ROOT, Role.ADMIN)
        return ctx

    def _resolve_refresh_workspace(
        self,
        params: Mapping[str, Any],
        *,
        ctx: RequestContext,
    ) -> tuple[ResolvedCodeWorkspace, str]:
        """Resolve one registered root and a contained relative refresh path."""

        if "workspace_root" in params:
            raise ValueError("workspace_root is not accepted; use root_slug")
        root_slug = params.get("root_slug")
        if not isinstance(root_slug, str) or not root_slug.strip():
            raise ValueError("root_slug is required")
        path = params.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path is required")
        try:
            relative_path = normalize_posix_relative_path(path)
        except (ResourceIdentityError, TypeError) as exc:
            raise ValueError(
                "path must be a non-empty relative path in the registered workspace"
            ) from exc
        try:
            workspace = CodeWorkspaceRegistryResolver(
                self.get_control_plane_store(),
                config=self._cfg,
            ).resolve_registered(ctx=ctx, root_slugs=(root_slug,))
        except WorkspaceResolutionError as exc:
            raise ValueError(f"registered workspace is {exc.reason}") from exc
        return workspace, relative_path

    def refresh_code_resource(self, params: dict) -> dict:
        ctx = self._require_code_workspace_admin(params)
        workspace, relative_path = self._resolve_refresh_workspace(params, ctx=ctx)
        result = self._get_code_resource_lifecycle_service().refresh(
            path=relative_path,
            workspace_root=str(workspace.physical_root),
            ctx=ctx,
            name=workspace.root_slug,
            tags=self._code_resource_tags(params),
            description=params.get("description"),
        )
        self.invalidate_code_retrieval_cache(ctx.account_id)
        self._start_outbox_worker()
        return result

    def upsert_code_resource(self, params: dict) -> dict:
        """Expose the existing one-path refresh/upsert lifecycle facade."""

        return self.refresh_code_resource(params)

    def invalidate_code_retrieval_cache(self, account_id: str | None = None) -> None:
        if self._code_retrieval_service is not None:
            self._code_retrieval_service.invalidate(account_id)

    def _get_tool_output_filter_service(self) -> ToolOutputFilterService:
        """Lazily construct the ContextFS-backed tool-output filter service."""

        if self._tool_output_filter_service is None:
            with self._init_lock:
                if self._tool_output_filter_service is None:
                    context_fs = self._get_context_fs()
                    if context_fs is None:
                        raise RuntimeError("ContextFS unavailable for tool-output storage")
                    self._tool_output_filter_service = ToolOutputFilterService(
                        ToolOutputRepository(context_fs),
                        self._cfg,
                    )
        return self._tool_output_filter_service

    def _tool_output_context(self, params: dict) -> RequestContext:
        ctx = params.get("_ctx") or self.build_context(params)
        explicit_agent = params.get("agentId") or params.get("agent_id")
        if self.get_auth_service().role_control_active() and not explicit_agent:
            raise ValueError("agentId is required when authentication is enabled")
        if not ctx.agent_id:
            raise ValueError("agentId is required")
        return ctx

    def filter_read(self, params: dict) -> dict:
        ctx = self._tool_output_context(params)
        return self._get_tool_output_filter_service().filter_read(params, ctx)

    def filter_bash(self, params: dict) -> dict:
        ctx = self._tool_output_context(params)
        return self._get_tool_output_filter_service().filter_bash(params, ctx)

    def read_tool_output_original(self, params: dict) -> dict:
        ctx = self._tool_output_context(params)
        with request_usage_scope(ctx), billing_scope(ctx, stage="tool_output_original"):
            _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_READ)
            result = self._get_tool_output_filter_service().recover_original(params, ctx)
            if result.get("ok"):
                _service_billing_record(
                    self, meter_key=MeterKey.OP_MEMORY_READ, stage="tool_output_original",
                    ctx=ctx, input_units=1,
                )
            return result

    # -- Lifecycle handlers ---------------------------------------------------

    def get_session_manager(self, ctx: RequestContext | None = None) -> SessionManager:
        if not self._cfg.role_control_enabled:
            return self._get_default_session_manager()
        from core.tenant_scope import current_tenant_scope
        scope = current_tenant_scope()
        account_id = ctx.account_id if ctx is not None else (scope.account_id if scope else self._default_account_id)
        if account_id == self._default_account_id:
            return self._get_default_session_manager()
        with self._init_lock:
            manager = self._tenant_session_managers.get(account_id)
            if manager is None:
                manager = self._create_session_manager()
                self._tenant_session_managers[account_id] = manager
            return manager

    @_serialize_lazy_initialization("_session_mgr")
    def _get_default_session_manager(self) -> SessionManager:
        if self._session_mgr is None:
            self._session_mgr = self._create_session_manager()
        return self._session_mgr

    def _create_session_manager(self) -> SessionManager:
        """Lazy-init SessionManager with current service dependencies."""
        # Ordinary SessionState bridge injection and durable runtime state
        # are separate concerns. Tool-result externalization needs the
        # ContextFS-backed runtime_extensions for its Strong Identity Turn
        # Ledger and TTL state even when the ordinary bridge is disabled.
        # With externalization disabled, the historical bridge-off path
        # remains a strict no-op and does not initialize ContextFS.
        from service.api import MemoryWriteAPI as _CheckpointWriteAPI
        checkpoint_fs = (self._write_api._fs
                         if isinstance(self._write_api, _CheckpointWriteAPI) else None)
        durable_runtime_state_enabled = bool(
            getattr(self._cfg, "session_state_bridge_enabled", True)
            or self._tool_result_externalizer is not None
            or checkpoint_fs is not None
        )
        session_state_context_fs = (
            (lambda: checkpoint_fs) if checkpoint_fs is not None else self._get_context_fs
            if durable_runtime_state_enabled
            else None
        )
        manager = SessionManager(
            get_llm=self.get_llm,
            fast_archive=self._fast_extraction_enabled(),
            get_write_api=self.get_write_api,
            get_agfs=self._get_context_fs,
            get_archive_store=self._get_archive_store,
            archive_store_required=self._use_sql_metadata,
            get_context_fs=session_state_context_fs,
            archive_max_count=self._cfg.archive_max_count,
            archive_merge_threshold=self._cfg.archive_merge_threshold,
            compression_quality_enabled=self._cfg.compression_quality_enabled,
            compression_quality_persist_metadata=self._cfg.compression_quality_persist_metadata,
            session_state_bridge_enabled=getattr(
                self._cfg,
                "session_state_bridge_enabled",
                True,
            ),
        )
        logger.info("SessionManager ready")
        return manager

    @_serialize_lazy_initialization("_archive_store", check_cached_storage=True)
    def _get_archive_store(self):
        """Cache only successful initialization so either backend can retry."""
        if self._archive_store is not None:
            return self._archive_store
        if self._use_sql_metadata:
            try:
                from session.sql_archive_store import SQLSessionArchiveStore
                self._archive_store = SQLSessionArchiveStore(
                    pool=self._get_shared_sql_pool(),
                )
                return self._archive_store
            except _StorageUnavailable:
                raise
            except Exception as exc:
                logger.error("Failed to create SQL archive store: %s", exc)
                return None
        if self._select_agfs_backend():
            try:
                from session import SessionArchiveStore
                client = self._get_agfs_client()
                agfs = AGFSContextFS(client=client, mount_prefix=self._mount_prefix)
                self._archive_store = SessionArchiveStore(fs=agfs)
                return self._archive_store
            except Exception as exc:
                logger.error("Failed to create AGFS archive store: %s", exc)
                return None
        return None

    def _get_agfs_client(self):
        if self._cfg.agfs_transport == "http":
            return create_agfs_client(self._cfg, http_client_class=AGFSClient)
        with self._init_lock:
            if self._native_agfs_client is None:
                self._native_agfs_client = create_agfs_client(self._cfg)
            return self._native_agfs_client

    def _get_agfs_fs(self):
        """Create a fresh ContextFS instance for session operations."""
        try:
            return self._get_context_fs()
        except Exception as exc:
            logger.warning("_get_agfs_fs failed: %s", exc)
            return None

    def _require_global_session_admin(self, params: dict | None) -> RequestContext | None:
        ctx = (params or {}).get("_ctx")
        auth = self.get_auth_service()
        if not isinstance(ctx, RequestContext):
            if auth.role_control_active():
                raise PermissionError("authenticated context required")
            return
        auth.require_role(ctx, Role.ROOT, Role.ADMIN)
        return ctx

    @_attribute_request_usage
    def prefetch(self, params: dict) -> dict:
        """Best-effort pre-compose retrieval staged into the session topic buffer."""
        if not getattr(self._cfg, "prefetch_enabled", False):
            return {"ok": True, "prefetched": 0, "reason": "disabled"}
        observation = response = None
        stages = {}
        stage = "search"
        try:
            ctx = params.get("_ctx") or self.build_context(params)
            session_id = params.get("sessionId") or ctx.session_id
            messages = params.get("messages", [])
            raw = params.get("prompt", "") or params.get("query", "") or extract_query(messages)
            query = sanitize_query(raw)
            if not query:
                return {"ok": True, "prefetched": 0, "reason": "empty_query"}
            _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_SEARCH)

            # Keep any late search result on the original buffer if cleanup detaches it.
            topic_buffer = self.get_session_manager().get_topic_buffer(session_id)
            observation = RecallObservation.start(self, ctx, "prefetch", query, params)
            top_k = _positive_int(
                params.get("prefetchTopK", getattr(self._cfg, "prefetch_top_k", 5)),
                5,
            )
            read_api = self.get_read_api()
            if self._cfg.skill_sedimentation_enabled:
                result = self._search_without_generated_skills(
                    read_api, query=query, ctx=ctx, top_k=top_k,
                    fill_content_for_top_k=0,
                )
            else:
                result = read_api.search_memory(
                    query=query,
                    ctx=ctx,
                    top_k=top_k,
                    fill_content_for_top_k=0,
                    mode="QUICK",
                    _include_message_evidence=False,
                    hints={"include_all_memories": True},
                )
            if observation:
                observation.search(result, "prefetch", top_k)
            stages["search"] = "success"
            stage = "staging"
            ordinary_hits = list(getattr(result, "hits", []) or [])
            hits = [
                _retrieved_block_to_seed_hit(hit)
                for hit in ordinary_hits[:top_k]
                if getattr(hit, "uri", "")
            ]
            if observation:
                topic_buffer.set_pending_injection(hits, staged=True)
            else:
                topic_buffer.set_pending_injection(hits)
            stages["staging"] = "success"
            stage = "billing"
            _service_billing_record(
                self,
                meter_key=MeterKey.OP_MEMORY_SEARCH,
                stage="prefetch",
                ctx=ctx,
                input_units=1,
                unit_name="call",
                sub_operation="prefetch",
                metadata={"prefetched": len(hits)},
            )
            stages["billing"] = "success"
            response = {"ok": True, "prefetched": len(hits)}
            if self._agfs_retrieval_enabled and result is not None:
                response["retrieval"] = {"mode": "vector_free", "status": "partial" if result.partial else "complete"}
            return response
        except Exception as exc:
            if observation:
                stages[stage] = "failed"
                observation.failure(exc, default=stage + "_failed" if stage != "search" else "retrieval_failed")
            if isinstance(exc, QuotaExceededError):
                raise
            logger.warning("prefetch failed: %s", exc, exc_info=True)
            return {"ok": False, "prefetched": 0, "error": str(exc)}
        finally:
            if observation:
                observation.replay["prefetch"] = stages
                retrieval_id = observation.save(response)
                if stages.get("staging") == "success":
                    if retrieval_id:
                        reference = (observation.prefetch_scope, retrieval_id)
                        for hit in hits:
                            hit.metadata["_prefetch_reference"] = reference
                    topic_buffer.publish_injection(hits)

    def session_working_set(self, params: dict | None = None) -> dict:
        params = params or {}
        ctx = self._require_global_session_admin(params)
        return {
            "ok": True,
            "sessions": self.get_session_manager(ctx).list_session_working_set(),
        }

    def evict_idle_sessions(self, params: dict) -> dict:
        ctx = self._require_global_session_admin(params)
        max_idle_seconds = _positive_int(params.get("maxIdleSeconds"), 0)
        evicted = self.get_session_manager(ctx).evict_idle_sessions(
            max_idle_seconds=max_idle_seconds,
            now_iso=params.get("nowIso"),
            ctx=ctx,
        )
        return {"ok": True, "evicted": evicted}

    def _code_memory_only_fallback_stats(
        self,
        *,
        status: str,
        reason: str,
    ) -> dict[str, Any]:
        """Build a safe code-retrieval projection when no outcome is available."""

        raw_mode = str(getattr(self._cfg, "code_retrieval_mode", "full") or "full")
        mode = "candidate_local" if raw_mode.strip().lower() == "candidate_local" else "full"
        return {
            "code_retrieval_enabled": bool(
                getattr(self._cfg, "code_retrieval_enabled", False)
            ),
            "code_retrieval_method": "candidate_local" if mode == "candidate_local" else "hybrid",
            "code_retrieval_routes": [],
            "code_route_hit_counts": {},
            "code_route_errors": {},
            "code_hydration_errors": 0,
            "code_index_read_errors": 0,
            "code_retrieval": {
                "mode": mode,
                "status": status,
                "evidence_count": 0,
                "reason": reason,
                "diagnostics": {
                    "mode": mode,
                    "reason": reason,
                    "duration_ms": 0,
                },
            },
        }

    @staticmethod
    def _format_code_memory_only_evidence(
        code_items: list[dict[str, Any]],
        budget: Mapping[str, int],
        rendered_entries=None,
    ) -> str:
        """Render canonical code entries without the generic memory formatter."""

        if not code_items:
            return ""

        lines = [
            "## Retrieved Code Evidence",
            CODE_EVIDENCE_UNTRUSTED_NOTICE,
            "The following code evidence was retrieved for the current request.",
            "",
        ]
        max_chars = max(0, int(budget.get("working_set", 0) or 0) * 4)
        locator_entries = format_code_evidence_entries(
            code_items,
            body_budget_chars=0,
        )
        reserved_chars = len("\n".join(lines + locator_entries))
        body_budget_chars = max(0, max_chars - reserved_chars - len(code_items))
        lines.extend(
            format_code_evidence_entries(
                code_items,
                body_budget_chars=body_budget_chars,
                rendered_entries=rendered_entries,
            )
        )
        return "\n".join(lines)

    def _compose_code_memory_only(
        self,
        *,
        messages: list[dict],
        query: str,
        ctx: RequestContext | None,
        budget: Mapping[str, int],
        observation=None,
    ) -> dict:
        """Compose only canonical code evidence, never the generic memory path."""

        code_items: list[dict[str, Any]] = []
        if not query:
            code_stats = self._code_memory_only_fallback_stats(
                status="zero_result",
                reason="empty_query",
            )
        elif ctx is None:
            code_stats = self._code_memory_only_fallback_stats(
                status="error",
                reason="context_unavailable",
            )
        else:
            try:
                # The disabled path uses the canonical service directly so it
                # returns its regular disabled diagnostics without constructing
                # full-mode ContextFS/ReadAPI dependencies.
                code_service = (
                    self._get_code_retrieval_service()
                    if bool(getattr(self._cfg, "code_retrieval_enabled", False))
                    else CodeRetrievalService(config=self._cfg)
                )
                raw_items, raw_stats = code_service.search(query, ctx, top_k=8)
                if not isinstance(raw_items, list) or not isinstance(raw_stats, Mapping):
                    raise RuntimeError("invalid code retrieval result")
                code_items = [
                    dict(item)
                    for item in raw_items
                    if isinstance(item, Mapping) and item.get("category") == "code"
                ]
                code_stats = dict(raw_stats)
            except Exception as exc:
                if observation:
                    observation.failure(exc)
                logger.warning("code-only compose retrieval unavailable")
                code_stats = self._code_memory_only_fallback_stats(
                    status="error",
                    reason="service_unavailable",
                )

        try:
            retrieved_evidence = self._format_code_memory_only_evidence(
                code_items, budget, **({"rendered_entries": observation.code_entries} if observation else {})
            )
            if observation:
                observation.working_text = retrieved_evidence
                observation.budget = max(0, budget.get("working_set", 0) * 4)
        except Exception as exc:
            if observation:
                observation.failure(exc)
            logger.warning("code-only compose evidence formatting unavailable")
            retrieved_evidence = ""
            code_stats = self._code_memory_only_fallback_stats(
                status="error",
                reason="formatting_unavailable",
            )

        stats = dict(code_stats)
        stats["code_memory_only"] = {
            "effective": True,
            "explicit_code_intent": bool(query),
            "skipped_generic_steps": list(_CODE_MEMORY_ONLY_SKIPPED_GENERIC_STEPS),
        }
        result = ComposedContext(
            retrieved_evidence=retrieved_evidence,
            estimated_tokens=(
                self._estimate_tokens(messages) + len(retrieved_evidence) // 4
            ),
            budget_used_by_slot={
                "identity": 0,
                "episodic": 0,
                "session": 0,
                "retrieved": len(retrieved_evidence) // 4,
            },
            stats=stats,
            messages=messages,
            archive_count=0,
            archive_included=False,
        )
        # Code-only callers consume the evidence from the dedicated response
        # slot.  Do not duplicate it into synthetic conversation messages:
        # the code-only contract permits evidence only in retrievedEvidence.
        return self._to_response(result, inject_retrieved_evidence=False)

    def _finalize_tool_result_projection(
        self,
        messages: list,
        *,
        state=None,
        ctx: RequestContext | None = None,
    ) -> list:
        if self._tool_result_governance is None:
            return messages
        return self._tool_result_governance.finalize_projection(
            messages,
            state=state,
            ctx=ctx,
        )

    def _govern_pending_buffer(
        self,
        session_id: str,
        ctx: RequestContext,
        *,
        _operation_held: bool = False,
    ) -> dict:
        if self._tool_result_governance is None:
            return {"governed": False, "changed": 0}
        return self._tool_result_governance.govern_pending_buffer(
            session_id,
            ctx,
            _operation_held=_operation_held,
        )

    @_guard_session_mutation
    def add_session_message(self, params: dict) -> dict:
        if self._tool_result_governance is not None:
            return self._tool_result_governance.add_session_message(params)
        session_id = params.get("sessionId", "unknown")
        ctx = params.get("_ctx") or self.build_context(params)
        return self.get_session_manager().add_message(
            session_id,
            params.get("role", "user"),
            params.get("content", ""),
            ctx,
            created_at=params.get("created_at"),
        )

    @_attribute_request_usage
    @_guard_session_mutation(policy=_SessionGuardPolicy(force_request_wait_when_guarded=True))
    def commit_session_buffer(self, params: dict) -> dict:
        session_id = params.get("sessionId", "unknown")
        ctx = params.get("_ctx") or self.build_context(params)
        _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_WRITE)
        buf = self.get_session_manager().get_or_create(session_id, ctx)
        pending_batch = buf.runtime_extensions.get(EXTENSION_KEY, {}).get("batch", {})
        if (buf.runtime_extensions.get(AGENT_TURN_PENDING) or pending_batch.get("agent_async")
                or self._agent_turn_projection_blocks(buf)):
            self._extraction_retry.wake_pending_agent_turn(ctx)
            return {"ok": False, "status": "processing", "retryable": True,
                    "reason": "agent_extraction_pending"}
        options = _archive_billing_options(self, ctx, "session_commit")
        if self._tool_result_governance is not None:
            return self._tool_result_governance.commit_session_buffer(params, **options)
        return self.get_session_manager().commit(
            session_id, ctx, wait=params.get("wait", False), **options,
        )

    @staticmethod
    def _externalization_disabled_error():
        from features.tool_result_externalization.store_base import (
            ToolResultExternalizationDisabledError,
        )

        return ToolResultExternalizationDisabledError(
            "tool-result externalization is disabled"
        )

    def list_tool_result_artifacts(self, params: dict) -> dict:
        if self._tool_result_governance is None:
            raise self._externalization_disabled_error()
        return self._tool_result_governance.list_tool_result_artifacts(params)

    def read_tool_result_artifact(self, params: dict) -> dict:
        if self._tool_result_governance is None:
            raise self._externalization_disabled_error()
        return self._tool_result_governance.read_tool_result_artifact(params)

    def attest_tool_result_source(
        self,
        envelope: dict,
        ctx: RequestContext,
    ) -> dict:
        if self._tool_result_governance is None:
            raise self._externalization_disabled_error()
        return self._tool_result_governance.attest_tool_result_source(
            envelope,
            ctx,
        )

    def search_tool_result_artifacts(self, params: dict) -> dict:
        if self._tool_result_governance is None:
            raise self._externalization_disabled_error()
        return self._tool_result_governance.search_tool_result_artifacts(params)

    @_guard_session_mutation(policy=_SessionGuardPolicy(refresh=False, save_state=False))
    def delete_session(self, params: dict) -> dict:
        """Delete all oGMemory resources owned by one Agent Session.

        This is oGMemory's authoritative Session deletion entry point. The
        caller must be a trusted ADMIN/ROOT lifecycle adapter, while the durable
        owner tuple prevents a privileged request from deleting a mismatched
        Session accidentally.
        """
        session_id = params.get("sessionId") or params.get("session_id") or ""
        if not session_id:
            raise ValueError("sessionId is required")
        ctx = params.get("_ctx") or self.build_context(params)
        role = ctx.role if isinstance(ctx.role, Role) else Role(str(ctx.role).upper())
        if role not in (Role.ADMIN, Role.ROOT):
            raise PermissionError("trusted_agent_lifecycle_adapter_required")
        if ctx.session_id != session_id:
            raise PermissionError("not_found_or_not_visible")

        mgr = self.get_session_manager()
        durable_owner = mgr.durable_session_owner(session_id, ctx)
        if durable_owner is not None and durable_owner != (ctx.user_id, ctx.agent_id):
            raise PermissionError("not_found_or_not_visible")
        try:
            cleanup_store = self._get_tool_result_cleanup_store()
        except Exception as exc:
            return {
                "ok": False,
                "cleaned": False,
                "status": 503,
                "retryable": True,
                "session_id": session_id,
                "steps": {
                    "artifacts": {"ok": False, "error": str(exc)},
                    "buffer": {"ok": False, "removed": False},
                },
            }
        buf = mgr.try_begin_session_cleanup(session_id, ctx)
        if buf is None:
            return {
                "ok": False,
                "status": 409,
                "error_code": "session_operation_in_progress",
            }
        if (
            self._tool_result_io_runner is not None
            and self._tool_result_io_runner.has_inflight(session_id)
        ):
            mgr.finish_session_cleanup(
                session_id,
                buf,
                remove=False,
                retry_pending=False,
            )
            return {
                "ok": False,
                "status": 409,
                "error_code": "tool_result_io_in_progress",
                "retryable": True,
            }

        steps: dict[str, dict] = {}
        all_succeeded = True
        try:
            try:
                from service.evidence_lifecycle import EvidenceLifecycle
                fs = self._get_context_fs()
                if fs is not None:
                    steps["evidence"] = {"ok": True, **EvidenceLifecycle(fs, self._get_outbox_store(fs)).delete_session(ctx)}
            except Exception as exc:
                all_succeeded = False
                return {"ok": False, "cleaned": False, "status": 503, "retryable": True,
                        "session_id": session_id, "steps": {"evidence": {"ok": False, "error": str(exc)}}}
            try:
                if self._use_sql:
                    from fs.sql_adapter.feedback_store import SQLFeedbackStore

                    # Erasure still applies after observation has been switched off.
                    SQLFeedbackStore(self._get_shared_sql_pool(), ensure=False, cfg=self._cfg).delete_session(ctx, session_id)
                deleted = mgr.delete_session_archives(session_id, ctx)
                steps["archives"] = {"ok": True, "deleted": deleted}
            except Exception as exc:
                all_succeeded = False
                steps["archives"] = {"ok": False, "error": str(exc)}

            if all_succeeded:
                try:
                    deleted = mgr.delete_persisted_session_state(session_id, ctx)
                    steps["session_state"] = {"ok": True, "deleted": deleted}
                except Exception as exc:
                    all_succeeded = False
                    steps["session_state"] = {"ok": False, "error": str(exc)}
            else:
                steps["session_state"] = {"ok": False, "skipped": True}

            # Artifacts are the backing data for Buffer stubs. Delete them last,
            # only after every other durable session resource is gone, so a
            # partial cleanup never re-enables a Buffer full of dangling refs.
            if all_succeeded:
                try:
                    deleted = cleanup_store.delete_session_artifacts(
                        session_id, ctx,
                    )
                    steps["artifacts"] = {"ok": True, "deleted": deleted}
                except Exception as exc:
                    all_succeeded = False
                    steps["artifacts"] = {"ok": False, "error": str(exc)}
            else:
                steps["artifacts"] = {
                    "ok": False,
                    "skipped": True,
                    "preserved": True,
                }

            steps["buffer"] = {"ok": all_succeeded, "removed": all_succeeded}
            return {
                "ok": all_succeeded,
                "cleaned": all_succeeded,
                "status": 200 if all_succeeded else 503,
                "retryable": not all_succeeded,
                "session_id": session_id,
                "steps": steps,
            }
        finally:
            mgr.finish_session_cleanup(
                session_id,
                buf,
                remove=all_succeeded,
                retry_pending=not all_succeeded,
            )

    @_attribute_request_usage
    def compose(self, params: dict | None) -> dict:
        """Keep optional feedback I/O outside the connection owning the session checkpoint."""
        params = params or {}
        if _code_memory_only_requested(params):
            return self._compose_impl(params)
        ctx = params.get("_ctx") or self.build_context(params)
        observation = RecallObservation.start(self, ctx, "compose", "", params)
        result = _run_session_mutation_guard(
            self, partial(self._compose_guarded_body, observation=observation), {**params, "_ctx": ctx},
        )
        if observation and result.get("ok") is not False:
            observation.save(result)
        return result

    def _compose_guarded_body(self, params: dict, *, observation=None) -> dict:
        ctx = params["_ctx"]
        quota = _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_SEARCH)
        compose_impl = self._compose_impl if quota is None else partial(self._compose_impl, quota=quota)
        if observation:
            compose_impl = partial(compose_impl, observation=observation)
        with ExitStack() as stack:
            if self._tool_result_externalizer is not None:
                session_id = params.get("sessionId") or ctx.session_id
                buf = self.get_session_manager().begin_managed_operation(session_id, ctx)
                stack.callback(buf.end_operation)
            result = _run_with_usage_scope(ctx, compose_impl, params, stage="compose")
        if result.get("ok") is not False:
            _service_billing_record(self, meter_key=MeterKey.OP_MEMORY_SEARCH, stage="compose", ctx=ctx, input_units=1)
        return result

    def _compose_impl(self, params: dict, *, quota: QuotaDecision | None = None, observation=None) -> dict:
        """Assemble memory context for the current turn.

        Pipeline with 3-layer architecture:
          1. Extract query + budget
          2. Read profile          (Layer 1 — stable identity, rarely changes)
          3. Collect archives       (Layer 1b — episodic history, semi-stable)
          4. Search working set     (Layer 3 — dynamic, changes every turn)
          4b. Get/compress session state (Layer 2 — updates every N turns)
          5. Build stable identity  (Layer 1 output → system message)
          5b. Build episodic + session state (→ system messages)
          6. Return (all context injected into messages as system messages)

        Memory context is injected into messages as system messages,
        ordered by stability (less dynamic first, more dynamic last):

          Before original messages:
            ## Profile            ← changes only on profile update
            ## Archive History    ← changes when sessions end
            ## Session State      ← updates every N turns
          After original messages:
            ## Working Set        ← changes every turn

        systemPromptAddition is empty for KV-cache efficiency.

        Args:
            params: Dict with optional keys:
                - messages: list[dict] - Current conversation messages
                - prompt: str - Direct query prompt (optional)
                - tokenBudget: int - Token budget (default: 128_000)

        Returns:
            Dict with:
                - messages: list[dict] - Messages with injected system messages
                - systemPromptAddition: str - Empty (content in messages)
                - systemPromptSuffix: str - Empty (content in messages)
                - memoryUserMessage: str - Empty (content in messages)
                - estimatedTokens: int - Total estimated tokens
                - archiveCount: int - Number of archives found
                - archiveIncluded: bool - Whether archives were injected
                - identityContext: str - Semantic slot: profile only
                - episodicContext: str - Semantic slot: archive history
                - sessionContext: str - Semantic slot: structured session state
        """
        code_memory_only = _code_memory_only_requested(params)
        if code_memory_only:
            messages = [
                message
                for message in params.get("messages", [])
                if not (isinstance(message, dict) and message.get("_ogmem"))
            ]
            prompt = params.get("prompt", "") or params.get("query", "")
            raw = prompt.strip() if prompt else extract_query(messages)
            query = sanitize_query(raw)
            token_budget = TokenBudget(total=params.get("tokenBudget", 128_000))
            budget_allocation = token_budget.allocate()
            try:
                ctx = params.get("_ctx") or self.build_context(params)
            except (
                AuthenticationError,
                AuthorizationError,
                ControlPlaneDisabledError,
                AccessDeniedError,
                PermissionError,
            ):
                raise
            except Exception:
                logger.warning("code-only compose context unavailable")
                ctx = None
            compose_code = partial(self._compose_code_memory_only,
                messages=messages,
                query=query,
                ctx=ctx,
                budget=budget_allocation,
            )
            if ctx is None:
                return compose_code()
            _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_SEARCH)
            observation = RecallObservation.start(self, ctx, "compose", query, params)
            if observation:
                compose_code = partial(compose_code, observation=observation)
            result = _run_with_usage_scope(ctx, compose_code, stage="compose")
            if result.get("ok") is not False:
                _service_billing_record(self, meter_key=MeterKey.OP_MEMORY_SEARCH, stage="compose", ctx=ctx, input_units=1)
                if observation:
                    observation.save(result)
            return result

        messages = (
            deepcopy(params.get("messages", []))
            if self._tool_result_externalizer is not None
            else params.get("messages", [])
        )
        prompt = params.get("prompt", "") or params.get("query", "")

        ctx = params.get("_ctx")
        compose_governance = None
        if self._tool_result_governance is not None:
            compose_governance = self._tool_result_governance.prepare_compose(
                params,
                messages,
            )
            params = compose_governance.params
            messages = compose_governance.messages
            ctx = compose_governance.ctx
        logger.info(
            "assemble entry: msgs=%d prompt_len=%d keys=%s",
            len(messages), len(prompt), sorted(params.keys()),
        )
        raw = prompt.strip() if prompt else extract_query(messages)
        query = sanitize_query(raw)

        if observation:
            observation.query = query

        # Step 1: Budget
        token_budget_value = params.get("tokenBudget", 128_000)
        token_budget = TokenBudget(total=token_budget_value)
        budget_allocation = token_budget.allocate()

        # Empty query: return messages unchanged
        if not query:
            messages = self._finalize_tool_result_projection(
                messages,
                state=compose_governance,
                ctx=ctx,
            )
            result = ComposedContext(
                messages=messages,
                estimated_tokens=self._estimate_tokens(messages),
                archive_count=0,
                archive_included=False,
            )
            return self._to_response(result)

        try:
            ctx = ctx or self.build_context(params)
        except Exception as exc:
            logger.warning("assemble build_context failed: %s", exc, exc_info=True)
            messages = self._finalize_tool_result_projection(
                messages,
                state=compose_governance,
                ctx=ctx,
            )
            result = ComposedContext(
                messages=messages,
                estimated_tokens=self._estimate_tokens(messages),
                archive_count=0,
                archive_included=False,
            )
            return self._to_response(result)

        # Each step degrades independently — a failure in one doesn't kill the rest
        session_id = params.get("sessionId") or ctx.session_id
        mgr = self.get_session_manager()
        topic_buffer = None
        try:
            if session_id:
                topic_buffer = mgr.get_topic_buffer(session_id)
        except Exception as exc:
            logger.warning("assemble topic buffer unavailable: %s", exc)

        try:
            if (
                topic_buffer is not None
                and session_id
                and getattr(self._cfg, "topic_detection_enabled", False)
            ):
                from session.topic_detector import TopicDetector

                buf = mgr.get_or_create(session_id, ctx=ctx)
                topic_messages = list(buf.messages)
                for idx, msg in enumerate(messages[-8:]):
                    role, content = _message_role_content(msg)
                    if role and content:
                        topic_messages.append(
                            SessionMessage(
                                id=f"compose_topic_{idx}",
                                role=role,
                                content=content,
                            )
                        )
                embedder = None
                if not self._agfs_retrieval_enabled:
                    try:
                        embedder = self._get_shared_embedder()
                    except Exception as exc:
                        logger.debug("topic detection embedder unavailable: %s", exc)
                topic_changed = topic_buffer.update_topic(
                    TopicDetector(embedder=embedder).detect(
                        topic_messages,
                        previous=topic_buffer.get_current_topic(),
                    )
                )
                if topic_changed:
                    topic_buffer.clear_injected_tracking()
        except Exception as exc:
            logger.warning("assemble topic detection failed: %s", exc)

        profile = ""
        identity_context = ""
        try:
            identity_slot = topic_buffer.get_cached_slot("identity") if topic_buffer else None
            if identity_slot is not None:
                identity_context = identity_slot.content
            else:
                profile = self._read_profile(ctx)
        except Exception as exc:
            logger.warning("assemble profile read failed: %s", exc)

        latest_archives, pre_archives = [], []
        episodic_context = ""
        archive_count_from_cache = None
        try:
            archive_slot = topic_buffer.get_cached_slot("archive_history") if topic_buffer else None
            if archive_slot is not None:
                episodic_context = archive_slot.content
                archive_count_from_cache = len(archive_slot.uris) or (
                    1 if episodic_context else 0
                )
            else:
                latest_archives, pre_archives = self._collect_archives(ctx, token_budget)
        except Exception as exc:
            logger.warning("assemble archive collection failed: %s", exc)

        working_set = []
        summary_items = []
        search_stats: dict = {}
        fatal_errors = self._fatal_read_errors()
        try:
            working_set, summary_items, search_stats = self._search_working_set(
                query, ctx, fatal_errors=fatal_errors, **({"observation": observation} if observation else {}),
            )
            working_set.extend(summary_items)
        except fatal_errors:
            raise
        except Exception as exc:
            if observation:
                observation.failure(exc)
            logger.warning("assemble working set search failed: %s", exc)

        injection_ticket = None
        try:
            if topic_buffer is not None:
                injection_ticket = mgr.capture_topic_injection(session_id, topic_buffer)
                pending_hits = injection_ticket.pending_hits if injection_ticket is not None else ()
                if injection_ticket is not None and pending_hits:
                    existing_memories = {
                        memory_identity(item["uri"], item.get("metadata")) for item in working_set
                        if isinstance(item, dict) and item.get("uri")
                    }
                    for hit in pending_hits:
                        uri = canonical_uri(hit.uri)
                        identity = memory_identity(uri, hit.metadata)
                        if observation:
                            observation.link_prefetch(hit, identity)
                        if not uri or identity in existing_memories or injection_ticket.was_injected(uri, hit.metadata):
                            continue
                        working_set.append(_seed_hit_to_working_set_item(hit))
                        existing_memories.add(identity)
        except Exception as exc:
            logger.warning("assemble pending injection merge failed: %s", exc)

        query_vector_available = search_stats.pop("decision_query_vector_available", False)
        delivery_stats = {}
        allowed_ranges = None
        if any(item.get("category") != "code" for item in working_set):
            graph_items = [item for item in working_set
                           if (item.get("metadata") or {}).get("retrieval_origin") == "graph_neighbor"]
            ordinary_items = [item for item in working_set
                              if (item.get("metadata") or {}).get("retrieval_origin") != "graph_neighbor"]
            read_many = None
            if not self._graph_enabled():
                def read_many(requests, read_ctx):
                    return self.get_read_api().read_memories(requests, read_ctx)
            working_set, delivery_stats = hydrate_evidence(
                ordinary_items, lambda uri, read_ctx, **kwargs: self.get_read_api().read_memory(uri, read_ctx, **kwargs),
                ctx, read_many=read_many, observe=bool(observation),
            )
            if observation:
                observation.hydrated("ordinary", ordinary_items, working_set.copy(), delivery_stats)
            if graph_items:
                graph_input = graph_items
                graph_items, graph_delivery = hydrate_evidence(
                    graph_items, lambda uri, read_ctx, **kwargs: self.get_read_api().read_memory(uri, read_ctx, **kwargs),
                    ctx, observe=bool(observation))
                if observation:
                    observation.hydrated("graph_neighbors", graph_input, graph_items, graph_delivery)
                working_set.extend(graph_items)
            search_stats["evidence_delivery"] = delivery_stats
            if observation:
                observation.decision_input = working_set.copy()
            working_set, decision_stats = self._rerank_decision_evidence(
                query,
                working_set,
                query_vector_available=query_vector_available,
            )
            if observation:
                observation.decision_output = working_set.copy()
                observation.replay["decision"] = decision_stats or {"skipped": True}
            if decision_stats is not None:
                search_stats["decision_rerank"] = decision_stats

            if getattr(self._cfg, "retrieval_passage_selection_enabled", False):
                from retrieval.passage_compaction import select_candidate_ranges

                if self._cfg.decision and self._cfg.decision.supports_retrieval_capacity():
                    allowed_ranges = select_candidate_ranges(
                        working_set, query=query, client_factory=self.get_decision_client, stats=search_stats,
                    )

        # Each step degrades independently — a failure in one doesn't kill the rest

        # Step 5a: Build stable identity (Profile only) → systemPromptAddition
        try:
            if not identity_context:
                identity_context = self._format_profile(
                    profile=profile,
                    budget=budget_allocation,
                )
                if topic_buffer is not None and identity_context:
                    topic_buffer.set_cached_slot(
                        "identity",
                        SlotContent(
                            content=identity_context,
                            uris=[f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/profile"],
                            tokens=len(identity_context) // 4,
                        ),
                    )
        except Exception as exc:
            logger.warning("assemble identity_context build failed: %s", exc)

        # Step 5b: Build episodic history (Archives only) → systemPromptSuffix prefix
        try:
            if not episodic_context:
                episodic_context = self._format_archives(
                    latest_archives=latest_archives,
                    pre_archives=pre_archives,
                    budget=budget_allocation,
                )
                if topic_buffer is not None and episodic_context:
                    topic_buffer.set_cached_slot(
                        "archive_history",
                        SlotContent(
                            content=episodic_context,
                            uris=[
                                ref.archive_uri
                                for ref in [*latest_archives, *pre_archives]
                                if ref.archive_uri
                            ],
                            tokens=len(episodic_context) // 4,
                        ),
                    )
        except Exception as exc:
            logger.warning("assemble episodic_context build failed: %s", exc)

        # Step 5c: Build dynamic working set → user message (preserves KV cache)
        if self._graph_enabled():
            def _format_graph_probe(items, allocation):
                copies, probe_ranges = [], ({} if allowed_ranges is not None else None)
                for item in items:
                    copy = {k: v for k, v in item.items() if k != "_evidence_diagnostic"}
                    copies.append(copy)
                    if probe_ranges is not None and id(item) in allowed_ranges:
                        probe_ranges[id(copy)] = allowed_ranges[id(item)]
                return self._format_working_set(copies, allocation, query=query, allowed_ranges=probe_ranges)

            working_set = self.get_read_api().append_graph_supplement(
                working_set, query, search_stats, ctx, budget_allocation, _format_graph_probe,
                **({"observe": True} if observation else {}))
        if observation:
            observation.record_graph_supplement(search_stats)
            observation.start_message(budget_allocation.get("working_set"), bool(working_set))
        working_set_msg = ""
        working_budget, message_context = budget_allocation, ""
        available_tokens = budget_allocation.get("working_set", 0)
        if available_tokens > 0:
            try:
                retrieval_diag = {} if observation else None
                message_evidence = self._retrieve_message_evidence(
                    query, ctx, **({"diagnostics": retrieval_diag} if observation else {}))
                if observation:
                    observation.record_message_retrieval(
                        message_evidence, status=retrieval_diag.get("retrieval"), error=retrieval_diag.get("error"),
                    )
                if message_evidence is not None and message_evidence.evidence:
                    from retrieval.evidence.context import render_evidence_context

                    heading = "## Message Evidence\n"
                    tokens = max(1, available_tokens // 4) if working_set else available_tokens
                    max_chars = min(30000, tokens * 4) - len(heading) - 2
                    if observation:
                        observation.record_message_budget(max_chars, heading)
                    if max_chars > 0:
                        context = render_evidence_context(message_evidence, max_chars=max_chars)
                        used_tokens = 0
                        if context.text:
                            message_context = heading + context.text
                            used_tokens = (len(message_context) + 5) // 4
                            working_budget = {**budget_allocation, "working_set": available_tokens - used_tokens}
                        if observation:
                            observation.record_message_render(context, used_tokens=used_tokens)
            except (AccessDeniedError, PermissionError) as exc:
                if observation:
                    observation.failure(exc)
            except Exception as exc:
                if observation:
                    observation.record_message_render_failed(exc)
                logger.warning("assemble message evidence formatting failed (%s)", type(exc).__name__)
        try:
            working_set_msg = self._format_working_set(
                working_set, working_budget, query=query, delivery_stats=delivery_stats, allowed_ranges=allowed_ranges,
                **({"observation": observation} if observation else {}),
            )
            if observation:
                observation.record_working_set(working_set_msg, delivery_stats)
        except (OperationDeadlineExceededError, UsagePersistenceError):
            raise
        except Exception as exc:
            if observation:
                observation.record_working_set_failed(exc)
            logger.warning("assemble working_set_msg build failed: %s", exc)
        if message_context and len(working_set_msg) + len(message_context) + 2 <= available_tokens * 4:
            working_set_msg = "\n\n".join(filter(None, (working_set_msg, message_context)))
            if observation:
                observation.record_message_join(joined=True)
        elif message_context and observation:
            observation.record_message_join(joined=False)

        if observation:
            observation.finish_compose(working_set_msg)

        # Step 4b: Get/compress session state → Layer 2 (updates every N turns)
        session_state_suffix = ""
        window_state = SessionWindowState()  # Default empty state
        try:
            window_state = self._get_session_state(session_id, ctx, quota=quota)
            skills_slot = topic_buffer.get_cached_slot("skills_summary") if topic_buffer else None
            if skills_slot is not None and skills_slot.content and not window_state.skills_text:
                window_state.skills_text = skills_slot.content
            elif topic_buffer is not None and window_state.skills_text and skills_slot is None:
                topic_buffer.set_cached_slot(
                    "skills_summary",
                    SlotContent(
                        content=window_state.skills_text,
                        tokens=len(window_state.skills_text) // 4,
                    ),
                )
            session_state_suffix = self._format_session_state(
                window_state, budget_allocation,
            )
        except Exception as exc:
            logger.warning("assemble session_state_suffix build failed: %s", exc)

        session_context = session_state_suffix

        # Step 5d: Trim archived messages from the message list.
        # If archives exist, the archived content is already represented in
        # episodic_context (position 2). Only keep unarchived messages
        # (session buffer) plus the current turn's new messages.
        trimmed_messages = messages
        try:
            session_id_for_buf = params.get("sessionId") or ctx.session_id
            if episodic_context and session_id_for_buf:
                mgr = self.get_session_manager()
                buf = mgr.get_or_create(session_id_for_buf)
                buf_count = len(buf.messages)

                # buf.messages are the unarchived messages recorded by
                # after_turn.  Prefer finding that exact suffix in the caller's
                # message list so current-turn messages after the buffer are
                # also preserved.  If matching fails, fall back to the named
                # tail margin above so this heuristic is explicit.
                pre_prompt_count = _bounded_message_count(
                    params.get("prePromptMessageCount", 0),
                    len(messages),
                )
                pre_prompt_messages = messages[:pre_prompt_count]
                conversation_messages = messages[pre_prompt_count:]

                if buf_count == 0:
                    keep_from = 0
                    trim_reason = "empty_buffer"
                    if conversation_messages:
                        logger.warning(
                            "compose archive trim skipped because session buffer "
                            "is empty; preserving messages: session=%s trace=%s "
                            "total=%d pre_prompt=%d",
                            getattr(ctx, "session_id", ""),
                            getattr(ctx, "trace_id", ""),
                            len(messages),
                            pre_prompt_count,
                        )
                else:
                    keep_from = _find_last_message_sequence_start(
                        conversation_messages,
                        buf.messages,
                    )
                    trim_reason = "matched_buffer"
                    if keep_from is None:
                        keep_from = _find_last_message_subsequence_start(
                            conversation_messages,
                            buf.messages,
                        )
                        trim_reason = "matched_buffer_subsequence"
                    if keep_from is None:
                        if "prePromptMessageCount" not in params:
                            logger.warning(
                                "compose archive trim using tail margin without "
                                "prePromptMessageCount: session=%s trace=%s "
                                "total=%d buf=%d margin=%d",
                                getattr(ctx, "session_id", ""),
                                getattr(ctx, "trace_id", ""),
                                len(messages),
                                buf_count,
                                _ARCHIVE_TRIM_UNMATCHED_TAIL_MARGIN,
                            )
                        keep_count = min(
                            len(conversation_messages),
                            buf_count + _ARCHIVE_TRIM_UNMATCHED_TAIL_MARGIN,
                        )
                        keep_from = len(conversation_messages) - keep_count
                        trim_reason = "tail_margin"

                if keep_from > 0:
                    kept_messages = conversation_messages[keep_from:]
                    trimmed_messages = pre_prompt_messages + kept_messages
                    logger.info(
                        "compose trimmed archived messages: total=%d buf=%d "
                        "pre_prompt=%d dropped=%d kept=%d reason=%s",
                        len(messages), buf_count, pre_prompt_count, keep_from,
                        len(trimmed_messages), trim_reason,
                    )
        except Exception as exc:
            logger.warning("compose archive trim failed, using full messages: %s", exc)

        # Also trim messages compressed by RollingCompressor if session_state exists.
        # turn_count_at_last_compress is a user-turn count, so derive the exact
        # compressed message span from the runtime buffer and token watermark.
        if session_state_suffix and window_state.turn_count_at_last_compress > 0:
            pre_prompt_count = _bounded_message_count(
                params.get("prePromptMessageCount", 0),
                len(trimmed_messages),
            )
            compressed_turns = window_state.turn_count_at_last_compress
            compressed_tokens = window_state.token_count_at_last_compress
            conversation_count = len(trimmed_messages) - pre_prompt_count

            if pre_prompt_count < len(trimmed_messages) and compressed_tokens > 0:
                conversation_messages = trimmed_messages[pre_prompt_count:]
                compressed_message_count = 0
                try:
                    session_id_for_buf = params.get("sessionId") or ctx.session_id
                    if session_id_for_buf:
                        buf = self.get_session_manager().get_or_create(
                            session_id_for_buf,
                        )
                        user_turns = 0
                        estimated_tokens = 0
                        for idx, msg in enumerate(buf.messages):
                            if msg.role == "user":
                                user_turns += 1
                            estimated_tokens += msg.estimated_tokens
                            if (
                                user_turns == compressed_turns
                                and estimated_tokens == compressed_tokens
                            ):
                                compressed_message_count = idx + 1
                                break
                            if (
                                user_turns > compressed_turns
                                or estimated_tokens > compressed_tokens
                            ):
                                break
                except Exception as exc:
                    logger.debug(
                        "compose compressed trim buffer span check failed; "
                        "preserving caller messages: %s",
                        exc,
                    )

                compression_covers_messages = False
                if (
                    compressed_message_count > 0
                    and len(conversation_messages) >= compressed_message_count
                ):
                    buffer_prefix = buf.messages[:compressed_message_count]
                    caller_prefix = conversation_messages[:compressed_message_count]
                    compression_covers_messages = [
                        _message_role_content(msg)
                        for msg in buffer_prefix
                    ] == [
                        _message_role_content(msg)
                        for msg in caller_prefix
                    ]

                if compression_covers_messages:
                    trimmed_messages = (
                        trimmed_messages[:pre_prompt_count]
                        + conversation_messages[compressed_message_count:]
                    )
                    logger.info(
                        "compose trimmed verified compressed messages "
                        "(compressed_turns=%d, compressed_messages=%d, "
                        "pre_prompt=%d, kept=%d)",
                        compressed_turns,
                        compressed_message_count,
                        pre_prompt_count,
                        len(trimmed_messages),
                    )
                else:
                    logger.debug(
                        "compose skipped compression trim because caller messages "
                        "are not confirmed in verified compressed buffer span "
                        "(compressed_turns=%d, compressed_tokens=%d, "
                        "compressed_messages=%d, pre_prompt=%d, conversation=%d)",
                        compressed_turns,
                        compressed_tokens,
                        compressed_message_count,
                        pre_prompt_count,
                        conversation_count,
                    )

        # Step 6: Assemble final output
        try:
            if compose_governance is not None:
                trimmed_messages = self._tool_result_governance.finalize_compose(
                    trimmed_messages,
                    state=compose_governance,
                    ctx=ctx,
                )
            system_prompt_suffix = "\n\n".join(
                p for p in [episodic_context, session_state_suffix] if p
            )

            archive_count = (
                archive_count_from_cache
                if archive_count_from_cache is not None
                else len(latest_archives) + len(pre_archives)
            )
            prompt_tokens = (
                len(identity_context) // 4
                + len(system_prompt_suffix) // 4
                + len(working_set_msg) // 4
            )
            msg_tokens = self._estimate_tokens(trimmed_messages)

            # Extract open_loops and uncertainties from window_state
            open_loops = window_state.open_loops if window_state else []
            uncertainties = window_state.uncertainties if window_state else []

            # Build budget metadata by slot
            budget_used_by_slot = {
                "identity": len(identity_context) // 4,
                "episodic": len(episodic_context) // 4,
                "session": len(session_context) // 4,
                "retrieved": len(working_set_msg) // 4,
            }

            # Create ComposedContext with all semantic slots populated
            result = ComposedContext(
                # Semantic slots
                identity_context=identity_context,
                episodic_context=episodic_context,
                session_context=session_context,
                task_context="",
                retrieved_evidence=working_set_msg,
                open_loops=open_loops,
                uncertainties=uncertainties,
                # Budget metadata
                estimated_tokens=msg_tokens + prompt_tokens,
                budget_used_by_slot=budget_used_by_slot,
                # Stats for analysis
                stats=search_stats,
                # Legacy compat
                messages=trimmed_messages,
                archive_count=archive_count,
                archive_included=archive_count > 0,
                system_prompt_suffix=system_prompt_suffix,
            )

            response = self._to_response(result)
            if injection_ticket is not None:
                consumed_uris = delivery_stats.get("delivered_uris", []) if working_set_msg else []
                consumed_units = (
                    delivery_stats.get("delivered_units", []) if working_set_msg else []
                )
                if self._cfg.retrieval_decision_rerank_enabled:
                    # Unit rendering also records its URI; only excess occurrences
                    # represent whole-node delivery. Keep public delivery stats intact.
                    whole_counts = Counter(consumed_uris)
                    whole_counts.subtract(unit["uri"] for unit in consumed_units)
                    consumed_uris = [uri for uri, count in whole_counts.items() if count > 0]
                mgr.confirm_topic_injection(injection_ticket, consumed_uris, consumed_units)
            if observation:
                observation.replay["assembly"] = "success"
            return response
        except Exception as exc:
            logger.warning("assemble final result construction failed: %s", exc, exc_info=True)
            trimmed_messages = self._finalize_tool_result_projection(
                trimmed_messages,
                state=compose_governance,
                ctx=ctx,
            )
            result = ComposedContext(
                messages=trimmed_messages,
                estimated_tokens=self._estimate_tokens(messages),
                archive_count=0,
                archive_included=False,
            )
            if observation:
                observation.failure(exc)
            return self._to_response(result)

    def _to_response(
        self,
        result: ComposedContext,
        *,
        inject_retrieved_evidence: bool = True,
    ) -> dict:
        """Convert ComposedContext to dict for the OpenClaw plugin.

        Message injection order (all go into messages as user role for KV-cache):
          1. Profile (identity_context) — stable prefix
          2. Episodic (archive history) — rarely changes
          3. Working Set (retrieved_evidence) — before question to avoid confirmation bias
          4. Original messages — grows each turn
          5. Session state — dynamic suffix

        systemPromptAddition/systemPromptSuffix/memoryUserMessage are empty —
        normal Compose context is in messages.  The isolated code-only branch
        deliberately keeps its evidence in the dedicated response field.
        """
        injected_messages = []

        if result.identity_context:
            injected_messages.append({"role": "user", "content": result.identity_context, "_ogmem": True})

        if result.episodic_context:
            injected_messages.append({"role": "user", "content": result.episodic_context, "_ogmem": True})

        injected_messages.extend(result.messages)

        if result.session_context:
            injected_messages.append({"role": "user", "content": result.session_context, "_ogmem": True})

        if inject_retrieved_evidence and result.retrieved_evidence:
            injected_messages.append({"role": "user", "content": result.retrieved_evidence, "_ogmem": True})

        return {
            "messages": injected_messages,
            "systemPromptAddition": "",
            "systemPromptSuffix": "",
            "memoryUserMessage": "",
            "estimatedTokens": result.estimated_tokens,
            "archiveCount": result.archive_count,
            "archiveIncluded": result.archive_included,
            "stats": result.stats,

            "identityContext": result.identity_context,
            "episodicContext": result.episodic_context or "",
            "sessionContext": result.session_context or "",
            "taskContext": result.task_context,
            "retrievedEvidence": result.retrieved_evidence,
            "openLoops": result.open_loops,
            "uncertainties": result.uncertainties,
            "budgetUsedBySlot": result.budget_used_by_slot,
        }

    def supports_feedback_observation(self) -> bool:
        """Return whether this service can serve SQL-backed feedback without I/O."""
        if getattr(self._cfg, "feedback_observation_enabled", False) is not True:
            return False
        try:
            return self._checked_storage_backend() == "sql"
        except (_StorageUnavailable, ValueError):
            return False

    @_serialize_lazy_initialization("_feedback_store")
    def _get_feedback_store(self):
        if not self.supports_feedback_observation():
            return None
        from fs.sql_adapter.feedback_store import SQLFeedbackStore

        if self._feedback_store is None:
            self._feedback_store = SQLFeedbackStore(self._get_shared_sql_pool(), cfg=self._cfg)
        return self._feedback_store

    def feedback_run(self, ctx, registration, next_sequence, *, snapshot=None):
        """Bind an authenticated host for this request outside the public transport payload."""
        from server.feedback import controlled_run

        return controlled_run(self._get_feedback_store(), ctx, registration, next_sequence, snapshot)

    def submit_feedback(self, params: dict) -> dict:
        from server.feedback import submit

        return submit(self, params.get("_ctx"), params.get("assessment"), params.get("receipt"), params.get("body"))

    def _process_feedback(self, event):
        from server.feedback import process

        process(self, event)

    def add_session_trace(self, params: dict) -> dict:
        """Persist one bounded agent event directly to SQL."""
        ctx = params.get("_ctx")
        if ctx is None:
            return {"ok": False, "error": "missing context", "retryable": False}

        event = params.get("event")
        if not isinstance(event, dict) or not event:
            return {
                "ok": False,
                "error": "missing event payload",
                "retryable": False,
            }

        event_id = str(params.get("eventId") or "").strip()
        session_id = str(params.get("sessionId") or "").strip()
        hook_type = str(params.get("hookType") or event.get("hook_type") or "unknown")
        if not event_id:
            return {"ok": False, "error": "missing event_id", "retryable": False}
        if len(event_id) > 64:
            return {
                "ok": False,
                "error": "event_id exceeds 64 characters",
                "retryable": False,
            }
        if not session_id or session_id == "unknown":
            return {"ok": False, "error": "missing session_id", "retryable": False}
        if len(session_id) > 128:
            return {
                "ok": False,
                "error": "session_id exceeds 128 characters",
                "retryable": False,
            }
        if len(hook_type) > 64:
            return {
                "ok": False,
                "error": "hook_type exceeds 64 characters",
                "retryable": False,
            }

        event_time = params.get("eventTime")
        if isinstance(event_time, str):
            try:
                event_time = _dt.fromisoformat(event_time.replace("Z", "+00:00"))
            except ValueError:
                return {
                    "ok": False,
                    "error": "invalid event_time",
                    "retryable": False,
                }
        if event_time is not None and not isinstance(event_time, _dt):
            return {
                "ok": False,
                "error": "invalid event_time",
                "retryable": False,
            }
        if isinstance(event_time, _dt) and event_time.tzinfo is None:
            event_time = event_time.replace(tzinfo=UTC)

        store = self._get_trace_event_store()
        if store is None:
            if unsupported := getattr(self, "_trace_store_unsupported_error", None):
                return {"ok": False, "error": unsupported, "error_code": "trace_unsupported_dialect", "retryable": False}
            return {
                "ok": False,
                "error": "trace store unavailable",
                "retryable": True,
            }

        try:
            lookup = getattr(store, "find_event", None)
            event_identity = dict(
                event_id=event_id, account_id=ctx.account_id, owner_space=ctx.user_space_name(),
                agent_id=ctx.agent_id, session_id=session_id, hook_type=hook_type,
            )
            is_turn_end = hook_type in ("turn_end", "Stop")

            def _find_existing():
                if callable(lookup):
                    hit = lookup(**event_identity)
                    if isinstance(hit, dict) and hit.get("ok") is True and "event_index" in hit:
                        return hit
                return None

            if is_turn_end and (existing := _find_existing()) is not None:
                return existing
            try:
                _service_billing_check_quota(self, ctx, MeterKey.OP_TRACE_INGEST)
            except QuotaExceededError:
                if not is_turn_end and (existing := _find_existing()) is not None:
                    return existing
                raise
            if is_turn_end:
                if (feedback_store := MemoryService._feedback_store_if_enabled(self, ctx)) is not None:
                    bound_gen = (
                        str(params.get("feedbackSessionGeneration") or "").strip()
                        if "feedbackSessionGeneration" in params
                        else feedback_store.begin_observation(replace(ctx, session_id=session_id), nowait=False)
                    )
                    if bound_gen:
                        event = {**event, "feedback_session_generation": bound_gen}
                    elif "feedback_session_generation" in event:
                        event = {k: v for k, v in event.items() if k != "feedback_session_generation"}
                elif "feedback_session_generation" in event:
                    event = {k: v for k, v in event.items() if k != "feedback_session_generation"}
            res = store.insert(**event_identity, content=event, event_time=event_time)
            if isinstance(res, dict) and res.get("ok") and res.get("inserted", True):
                _service_billing_record(
                    self,
                    meter_key=MeterKey.OP_TRACE_INGEST,
                    stage="trace_ingest",
                    ctx=ctx,
                    input_units=1,
                    unit_name="events",
                    idempotency_key=event_id,
                )
            return res
        except QuotaExceededError:
            raise
        except Exception as exc:
            logger.warning(
                "add_session_trace failed session=%s: %s",
                session_id[:8],
                exc,
            )
            return {
                "ok": False,
                "error": "trace persistence unavailable",
                "error_code": "trace_persistence_unavailable",
                "retryable": True,
            }

    def _process_agent_memory(self, event, *, require_model_quota=None):
        from server.agent_memory import process_trace_memory

        fs = self._get_context_fs()
        with request_usage_scope(RequestContext(**event.payload["context"])):
            feedback = (self._get_feedback_store if self.supports_feedback_observation() else None)
            process_trace_memory(
                event, get_feedback_store=feedback, trace_store=self._get_trace_event_store(),
                outbox=self._get_outbox_store(fs), fs=fs, llm=self.get_llm(),
                require_model_quota=require_model_quota,
                directory_summary_enabled=self._cfg.directory_summary_enabled,
                vector_index=None if self._agfs_retrieval_enabled else self._get_shared_vector_index(),
                embedder=None if self._agfs_retrieval_enabled else self._get_shared_embedder(),
            )

    @staticmethod
    def _feedback_store_if_enabled(service, ctx: RequestContext):
        supports = getattr(service, "supports_feedback_observation", None)
        if callable(supports) and supports() and ctx.agent_id:
            return service._get_feedback_store()
        return None

    def begin_trace_feedback_generation(self, ctx: RequestContext, session_id: str) -> str | None:
        """Capture or create the session generation bound to a trace batch on initial capture."""
        feedback_store = MemoryService._feedback_store_if_enabled(self, ctx)
        if feedback_store is None or not session_id or session_id == "unknown":
            return None
        return feedback_store.begin_observation(replace(ctx, session_id=session_id), nowait=False)

    def finalize_session_trace(self, params: dict) -> dict:
        """Finalize the turn-end-bounded turn containing ``stopEventIndex``."""
        ctx = params.get("_ctx")
        if ctx is None:
            return {"ok": False, "error": "missing context", "retryable": False}
        session_id = str(params.get("sessionId") or "").strip()
        try:
            stop_event_index = int(params.get("stopEventIndex") or 0)
        except (TypeError, ValueError):
            return {
                "ok": False,
                "error": "invalid stop_event_index",
                "retryable": False,
            }
        if not session_id or session_id == "unknown":
            return {"ok": False, "error": "missing session_id", "retryable": False}
        if stop_event_index <= 0:
            return {
                "ok": False,
                "error": "invalid stop_event_index",
                "retryable": False,
            }

        store = self._get_trace_event_store()
        if store is None:
            if unsupported := getattr(self, "_trace_store_unsupported_error", None):
                return {"ok": False, "error": unsupported, "error_code": "trace_unsupported_dialect", "retryable": False}
            return {
                "ok": False,
                "error": "trace store unavailable",
                "retryable": True,
            }
        try:
            finalize_kwargs: dict[str, Any] = dict(
                account_id=ctx.account_id, owner_space=ctx.user_space_name(),
                agent_id=ctx.agent_id, session_id=session_id, stop_event_index=stop_event_index,
            )
            if write_batch_id := str(params.get("writeBatchId") or "").strip():
                finalize_kwargs["expected_batch_id"] = write_batch_id
            bound = replace(ctx, session_id=session_id)
            feedback_store = MemoryService._feedback_store_if_enabled(self, ctx)
            finalized = store.finalize_session(**finalize_kwargs)
            generation = (
                str(finalized.pop("feedback_session_generation", "") or "").strip()
                or str(params.get("feedbackSessionGeneration") or "").strip()
                or None
            )
            if feedback_store is not None and finalized.get("uri") and generation is not None:
                try:
                    outbox = self._get_outbox_store(self._get_context_fs())
                    if outbox is None:
                        raise RuntimeError("feedback outbox unavailable")
                    if feedback_store.enqueue_trace_assessment(bound, finalized["uri"], generation=generation, outbox=outbox):
                        self._start_outbox_worker()
                except Exception as exc:
                    # The sealed turn and ASSESS_TRACE key are stable across finalization retries.
                    raise RuntimeError("trace feedback enqueue failed") from exc
            if self._cfg.agent_memory_enabled and ctx.agent_id and finalized.get("uri"):
                from server.agent_memory import trace_memory_event

                outbox = self._get_outbox_store(self._get_context_fs())
                if outbox is None:
                    raise RuntimeError("agent memory outbox unavailable")
                event = trace_memory_event(finalized["uri"], replace(ctx, session_id=session_id))
                outbox.register_once(event, ctx)
                finalized["agent_memory_event_id"] = event.event_id
                self._start_outbox_worker()
            if self._cfg.skill_sedimentation_enabled:
                queued = store.enqueue_skill_candidate_from_trace(
                    account_id=ctx.account_id,
                    agent_id=ctx.agent_id,
                    session_id=session_id,
                    turn_id=str(finalized["turn_id"]),
                    trace_uri=str(finalized["uri"]),
                )
                finalized["skill_candidate_id"] = queued["candidate_id"]
            return finalized
        except ValueError as exc:
            logger.warning(
                "finalize_session_trace failed session=%s: %s",
                session_id[:8],
                exc,
            )
            return {
                "ok": False,
                "error": "invalid trace boundary",
                "error_code": "invalid_trace_boundary",
                "retryable": False,
            }
        except Exception as exc:
            logger.warning(
                "finalize_session_trace failed session=%s: %s",
                session_id[:8],
                exc,
            )
            return {
                "ok": False,
                "error": "trace finalization unavailable",
                "error_code": "trace_finalization_unavailable",
                "retryable": True,
            }

    @contextmanager
    def _session_mutation_scope(self, ctx, *, refresh=True):
        with request_usage_scope(ctx), self._session_mutation_lock(ctx, refresh=refresh) as guard:
            yield guard

    @contextmanager
    def _session_mutation_lock(self, ctx, *, refresh):
        import time

        from fs.sql_adapter.session_mutation import active_session_guard
        from service.api import MemoryWriteAPI
        nested = active_session_guard() is not None
        if self._write_api is None and self._use_sql:
            from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn

            driver = infer_sql_driver_for_dialect_or_dsn(
                self._cfg.sql_dialect, self._cfg.sql_connection_string
            )
            deadline = time.monotonic() + 1.0
            try:
                pool = self._get_shared_sql_pool(deadline=deadline)
            except Exception as exc:
                if isinstance(exc, TimeoutError) or driver.is_connection_error(exc):
                    raise SessionMutationBusyError("session mutation dialect discovery unavailable") from exc
                raise
            with SQLContextFS.configured_session_mutation_lock(
                pool.connection_string, ctx, dialect=pool.sql_dialect.name,
                slots=pool.session_mutation_slots, timeout_seconds=max(0, deadline - time.monotonic()),
            ) as guard:
                try:
                    if refresh and not nested:
                        self._load_extraction_recovery_before_accumulation(ctx.session_id, ctx, force_reload=True)
                except SessionOperationInProgress:
                    raise
                except Exception as exc:
                    raise RecoveryNeedsConfirmationError("durable session refresh failed: " + str(exc)) from exc
                yield guard
            return
        if isinstance(self._write_api, MemoryWriteAPI):
            fs = self._write_api._fs
        elif self._write_api is not None:
            yield None
            return
        else:
            manager = self.get_session_manager()
            fs = manager._get_context_fs() if callable(manager._get_context_fs) else self._get_context_fs()
            if fs is not None:
                manager._get_context_fs = lambda: fs
        acquire = (getattr(type(fs), "session_mutation_lock", None)
                   or getattr(type(fs), "session_recovery_lock", None))
        if not callable(acquire):
            yield None
            return
        if callable(getattr(type(fs), "active_session_recovery", None)):
            nested = fs.active_session_recovery() is not None
        from session.session_state import SessionState
        with acquire(fs, SessionState.state_uri(ctx.account_id, ctx.session_id), ctx) as guard:
            try:
                if refresh and not nested:
                    self._load_extraction_recovery_before_accumulation(ctx.session_id, ctx, force_reload=True)
            except SessionOperationInProgress:
                raise
            except Exception as exc:
                raise RecoveryNeedsConfirmationError("durable session refresh failed: " + str(exc)) from exc
            yield guard

    def _load_extraction_recovery_before_accumulation(self, session_id, ctx, *, force_reload=False):
        """Load once without creating any model, embedder or extraction API."""
        from service.api import MemoryWriteAPI
        manager = self.get_session_manager()
        if manager.extraction_recovery_loaded(session_id, ctx) and not force_reload:
            return
        if isinstance(self._write_api, MemoryWriteAPI):
            fs = self._write_api._fs
        elif self._write_api is not None:
            # Legacy integrations with mocked/in-process writers do not have
            # the persistent accepted-candidate and node-receipt contract.
            return
        elif callable(manager._get_context_fs):
            fs = manager._get_context_fs()
        else:
            fs = self._get_context_fs()
        if fs is None:
            return
        if not (callable(getattr(type(fs), "read_node", None))
                and callable(getattr(type(fs), "write_node", None))):
            return
        manager.require_extraction_recovery(session_id)
        # Bind a new, empty buffer only after its durable owner is validated.
        manager.get_or_create(session_id)
        manager.enable_extraction_recovery(session_id, ctx, fs, force_reload=force_reload)

    def _queue_extraction_recovery(self, ctx, error, *, archive_id, client_request_id):
        from service.extraction_retry import background_retry_running
        if (not isinstance(error, ExtractionIncompleteError) or isinstance(error, OperationDeadlineExceededError)
                or background_retry_running()):
            return None
        kind = ("memory_card_format" if isinstance(error, MemoryCardFormatError) else
                "llm_transient" if isinstance(error, LLMTransientError) else "")
        fields = error_fields(error, client_request_id)
        task = self._extraction_retry.register(
            ctx, {"error": str(error), "failure_kind": kind, **fields,
                  "extraction_archive_id": archive_id, "client_request_id": client_request_id})
        if task is None or task.get("status") not in {"queued", "running"}:
            return None
        return {"ok": True, "status": "queued", "reason": kind or "extraction_incomplete",
                "request_id": client_request_id, "source_status": "CHECKPOINTED", "semantic_status": "PENDING",
                "recovery_task": task, "last_error": str(error), **fields}

    def _agent_turn_journal(self, ctx):
        from session.session_manager import generate_archive_id

        mgr = self.get_session_manager()
        buf = mgr.get_or_create(ctx.session_id, ctx)
        extensions = buf.runtime_extensions
        pending = extensions.get(EXTENSION_KEY, {}).get("batch")
        if pending:
            if pending.get("agent_async"):
                return ExtractionBatchJournal.resume(mgr, buf, ctx), None
            return None, 1
        request_id = extensions.get(AGENT_TURN_PENDING)
        if not request_id:
            return None, None
        if buf.extraction_in_progress or buf.lifecycle_prepare_in_progress or buf.compaction_prepare_archive_id:
            return None, 1
        barrier = extensions.get(AGENT_TURN_PROJECTION_BARRIER)
        receipts = extensions.get(OUTCOMES_KEY, {}).get("entries", {})
        if barrier is not None:
            projection = self._agent_turn_projection_status(barrier)
            if projection == "FAILED":
                return None, 5
            if projection not in {"DONE", "NOT_REQUIRED"}:
                return None, 1
        else:
            for receipt in receipts.values():
                if needs_projection_refresh(receipt):
                    resolved = self._resolve_write_outcome(receipt)
                    if resolved["projection_status"] in {"PENDING", "UNKNOWN"}:
                        return None, 1
        source = list(buf.messages[buf.extraction_watermark:])
        if not source:
            raise RecoveryNeedsConfirmationError("accepted agent turn has no pending source")
        state = self._build_incremental_extraction_state(buf, incremental=source)
        extensions.pop(AGENT_TURN_PENDING)
        ready_at_ms = extensions.pop(AGENT_TURN_READY_AT, None)
        extensions.pop(AGENT_TURN_PROJECTION_BARRIER, None)
        try:
            journal = ExtractionBatchJournal(
                mgr, buf, ctx, source, archive_id=generate_archive_id(),
                messages=state["messages"], session_time=state["session_time"],
                session_summary=buf.extraction_summary, tool_stats_text=state["tool_stats_text"],
                client_request_id=request_id,
                request_source_ids=receipts.get(request_id, {}).get("source_message_ids", ()),
                extraction_config=self._new_extraction_config(buf),
                agent_async=True, ready_at_ms=ready_at_ms,
            )
        except Exception:
            extensions[AGENT_TURN_PENDING] = request_id
            if ready_at_ms is not None:
                extensions[AGENT_TURN_READY_AT] = ready_at_ms
            if barrier is not None:
                extensions[AGENT_TURN_PROJECTION_BARRIER] = barrier
            raise
        return journal, None

    def _agent_turn_projection_status(self, barrier):
        return self._resolve_write_outcome({
            "outbox_tracking_complete": barrier["outbox_tracking_complete"],
            "outbox_events": barrier["event_refs"],
        })["projection_status"]

    def _agent_turn_projection_blocks(self, buf):
        barrier = buf.runtime_extensions.get(AGENT_TURN_PROJECTION_BARRIER)
        return barrier is not None and self._agent_turn_projection_status(barrier) not in {"DONE", "NOT_REQUIRED"}

    def _dispose_agent_turn(self, mgr, buf, ctx):
        with buf.session_state_save_lock:
            with buf.extraction_lock:
                pending = buf.runtime_extensions.get(EXTENSION_KEY, {}).get("batch", {})
                queued = buf.runtime_extensions.get(AGENT_TURN_PENDING)
                if (not queued and not pending.get("agent_async") and
                        not self._agent_turn_projection_blocks(buf)):
                    return None
                if buf.ordinary_turns_in_progress:
                    return {"disposed": False, "flushed": False, "status": "processing",
                            "retryable": True, "reason": "ordinary_turn_in_progress"}
                waiting = {message.id for message in buf.messages[buf.extraction_watermark:]}
                waiting.difference_update(pending.get("message_ids", ()))
                if waiting and not queued:
                    entries = buf.runtime_extensions.get(OUTCOMES_KEY, {}).get("entries", {})
                    request_id = next((key for key, outcome in reversed(entries.items())
                                       if outcome.get("source_status") == "BUFFERED"
                                       and not waiting.isdisjoint(outcome.get("source_message_ids", ()))), None)
                    if not request_id:
                        return {"disposed": False, "flushed": False, "status": "processing",
                                "retryable": True, "reason": "agent_extraction_pending"}
                    buf.runtime_extensions[AGENT_TURN_PENDING] = request_id
                    buf.runtime_extensions[AGENT_TURN_READY_AT] = time_ns() // 1_000_000
                ready_at_ms = buf.runtime_extensions.get(AGENT_TURN_READY_AT)
            if waiting and not queued and not mgr.save_session_state(buf.session_id, ctx):
                with buf.extraction_lock:
                    buf.runtime_extensions.pop(AGENT_TURN_PENDING, None)
                    buf.runtime_extensions.pop(AGENT_TURN_READY_AT, None)
                raise RecoveryPersistenceError("agent turn flush could not be saved")
        self._extraction_retry.wake_pending_agent_turn(ctx, ready_at_ms)
        return {"disposed": True, "flushed": False, "status": "background_flush_dispatched"}

    @staticmethod
    def _is_fast_partial(write_result) -> bool:
        return bool(
            write_result.get("fast_partial")
            and write_result.get("writes_completed", 0) > 0
            and write_result.get("recovery_mode") != "source_only"
            and write_result.get("failed_nodes")
        )

    @staticmethod
    def _archived_extraction_outcome(write_result, request_id):
        fast_partial = MemoryService._is_fast_partial(write_result)
        degraded = not fast_partial and bool(
            write_result.get("degraded") or write_result.get("recovery_mode") == "source_only"
        )
        semantic_status = "PARTIAL" if fast_partial else "DEGRADED" if degraded else "COMPLETE"
        outcome = {
            "semantic_status": semantic_status,
            "request_status": "DEGRADED" if degraded else "PROJECTING",
            "accepted": True,
            "writes_completed": write_result.get("writes_completed", 0),
            "candidates_extracted": write_result.get("candidates_extracted", 0),
        }
        if fast_partial:
            outcome["recovery_mode"] = "partial"
            outcome["failed_nodes"] = [
                {"status": "degraded", **deepcopy(item)} for item in write_result.get("failed_nodes", [])
            ]
            outcome["error_detail"] = {
                "code": "EXTRACTION_PARTIAL",
                "component": "extraction",
                "request_id": request_id,
                "retry_action": "none",
                "cause": {"message": str(write_result.get("reason", "fast extraction partial candidate degradation"))[:1000]},
            }
        elif degraded:
            outcome["recovery_mode"] = write_result.get("recovery_mode", "source_only")
            outcome["failed_nodes"] = deepcopy(write_result.get("failed_nodes", []))
            outcome["error_detail"] = {
                "code": "EXTRACTION_PARTIAL" if outcome["recovery_mode"] == "partial" else "EXTRACTION_SOURCE_ONLY",
                "component": "extraction", "request_id": request_id, "retry_action": "manual_review",
                "cause": {"message": str(write_result.get("reason", "source preserved after recovery"))[:1000]},
            }
        if write_result.get("deferred_items"):
            outcome["deferred_items"] = deepcopy(write_result["deferred_items"])
        return outcome

    def _agent_turn_summary_request(self, ctx, journal, snapshot):
        if journal.fast_extraction:
            return None
        from extraction.summary_generator import SUMMARY_PROMPT, SUMMARY_SCHEMA
        from session.compressor import SessionCompressor

        batch = journal.batch
        messages = batch["messages"]
        if not messages or source_only_reason():
            return None
        archived = [{"role": m.role, "content": m.content, "id": m.id, "created_at": m.created_at}
                    for m in snapshot]
        summary_rows = [(m["id"], m["role"], m["content"]) for m in archived if m["role"] != "assistant"]
        if (any(not isinstance(m["content"], str) for m in archived)
                or summary_rows != [(m["id"], m["role"], m["content"]) for m in messages]):
            return None
        source, participants = self._session_summary_source(messages)
        if not source or len(source) > 8000:
            return None
        summary_checkpoint = journal.checkpoint("summary")
        if (not journal.has_stage("agent_turn_summaries")
                and (journal.has_stage("history_archive") or summary_checkpoint.has_stage("session_summary")
                     or "summary" in batch["slots"])):
            return None
        manager = journal.manager
        llm = manager._archive_compression_llm(journal)
        if llm is None or llm is not self.get_llm():
            return None
        archive_inputs = manager._archive_compression_inputs(archived, ctx.session_id, ctx, llm, batch["archive_id"])
        if archive_inputs["prev_overview"] or archive_inputs["prev_abstract"]:
            return None
        conversation = [{"role": m["role"], "content": m["content"]} for m in archived]
        archive_prompt, archive_schema = SessionCompressor.compression_text_request(
            json.dumps(conversation, ensure_ascii=False))
        session_time = _parse_session_time(batch.get("session_time"))
        l0_prompt = SUMMARY_PROMPT.format(
            session_time=session_time.strftime("%Y-%m-%d") if session_time else "unknown",
            participants=participants or "unknown",
            conversation="Use the messages above whose role is not assistant.",
        )
        prompt = ("Produce one JSON object. Use all messages for the top-level overview and abstract. "
                  "Put the second task's fields inside session_summary, based only on its specified messages.\n\n"
                  + archive_prompt + "\n\n" + l0_prompt)
        schema = {"type": "object", "properties": {**archive_schema["properties"], "session_summary": SUMMARY_SCHEMA},
                  "required": [*archive_schema["required"], "session_summary"]}
        inputs = {"archive": archive_inputs, "session_time": batch.get("session_time"),
                  "prompt": prompt, "schema": schema}
        return inputs, llm, session_time, participants

    def _generate_agent_turn_summaries(self, ctx, manager, inputs, messages, llm, session_time, participants):
        from extraction.summary_generator import SUMMARY_SCHEMA, SessionSummaryGenerator

        check_deadline()
        try:
            response = llm.complete_json(inputs["prompt"], inputs["schema"])
        except (OperationDeadlineExceededError, LLMTransientError):
            raise
        except Exception:
            logger.info("Agent turn joint summary request failed; preparing the two summaries separately")
            response = None
        check_deadline()
        response = response if isinstance(response, dict) else {}
        overview, abstract = response.get("overview"), response.get("abstract")
        summary = response.get("session_summary")
        if (isinstance(overview, str) and overview.strip() and isinstance(abstract, str) and abstract.strip()
                and isinstance(summary, dict)
                and all(isinstance(summary.get(key), str) for key in SUMMARY_SCHEMA["required"])):
            generator = SessionSummaryGenerator(llm)
            formatted = generator.format_summary(summary)
            candidate = (generator.build_candidate(summary, formatted, session_time, participants, ctx.session_id)
                         if formatted.strip() else None)
        else:
            overview, abstract = manager._compute_archive_compression(inputs["archive"], llm)
            candidate = self._generate_summary_candidate(messages, session_time, ctx.session_id, llm)
        return {"archive": {"overview": overview, "abstract": abstract[:100]},
                "candidate": asdict(candidate) if candidate is not None else None}

    @contextmanager
    def _parallel_agent_turn_summaries(self, ctx, journal, snapshot):
        from core.model_stage import stage_collector_scope, wait_model_result

        request = self._agent_turn_summary_request(ctx, journal, snapshot)
        if request is None:
            with journal.manager.parallel_archive_compression(snapshot, ctx.session_id, ctx, journal) as archive:
                yield archive, None
            return
        inputs, llm, session_time, participants = request
        cached = journal.load_stage("agent_turn_summaries", inputs)
        archive = {"inputs": inputs["archive"], "llm": llm, "result": cached["archive"] if cached else None}
        candidate_future = Future()
        if cached is not None:
            candidate_future.set_result(CandidateMemory(**cached["candidate"]) if cached["candidate"] else None)
            yield archive, candidate_future
            return
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="agent-turn-summaries") as pool:
            future = pool.submit(copy_context().run, self._generate_agent_turn_summaries,
                                 ctx, journal.manager, inputs, deepcopy(journal.batch["messages"]),
                                 llm, session_time, participants)

            def collect():
                if archive["result"] is None and future.done() and future.exception() is None:
                    result = future.result()
                    journal.save_stage("agent_turn_summaries", inputs, result)
                    archive["result"] = result["archive"]
                    candidate_future.set_result(
                        CandidateMemory(**result["candidate"]) if result["candidate"] else None)
                elif future.done() and future.exception() is not None and not candidate_future.done():
                    candidate_future.set_exception(future.exception())

            with stage_collector_scope(collect):
                try:
                    yield archive, candidate_future
                finally:
                    try:
                        wait_model_result(future)
                    except Exception:
                        if not future.done() or future.exception() is None:
                            raise
                    else:
                        collect()

    def _process_agent_turn(self, ctx, journal, publication_scope):
        if not source_only_reason():
            _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_WRITE)
        mgr = journal.manager
        batch = journal.batch
        request_id, archive_id = batch["client_request_id"], batch["archive_id"]
        snapshot = [SessionMessage(**message) for message in batch["snapshot"]]
        write_api = self.get_write_api()
        with (
            billing_scope(ctx, transport="worker", stage="after_turn"),
            self._parallel_agent_turn_summaries(ctx, journal, snapshot) as (compression, summary_future),
        ):
            write_result = (self._chunk_and_extract_recoverable(
                write_api, ctx, ctx.session_id, journal, publication_scope=publication_scope,
                summary_future=summary_future,
            ) if batch["messages"] else {})
        if self._write_result_has_failures(write_result):
            if not journal.has_retryable_write_failure():
                raise RecoveryNeedsConfirmationError("memory write outcome requires confirmation")
            raise ExtractionIncompleteError("memory extraction write failed")
        with publication_scope():
            commit = mgr.commit_snapshot(
                ctx.session_id, snapshot, ctx, wait=True, archive_id=archive_id,
                compression_work=compression, compression_checkpoint=journal,
            )
            if not commit.get("archived"):
                if commit.get("status") == "needs_confirmation":
                    raise RecoveryNeedsConfirmationError(commit.get("error") or "archive requires confirmation")
                raise RecoveryPersistenceError(commit.get("error") or "agent turn archive not committed")
            if write_result.get("candidates_extracted", 0):
                journal.buffer.extraction_summary = _update_extraction_summary(
                    journal.buffer.extraction_summary, write_result)
            self._invalidate_identity_cache_if_profile_written(ctx.session_id, write_result)
            with billing_scope(ctx, transport="worker", stage="after_turn"):
                _service_billing_record(
                    self, meter_key=MeterKey.OP_MEMORY_WRITE, stage="after_turn", ctx=ctx,
                    input_units=_billing_messages_chars(batch["messages"] or snapshot), unit_name="chars",
                    idempotency_key=f"after_turn:{archive_id}",
                )
            journal.finish(outcome=self._archived_extraction_outcome(write_result, request_id),
                           resolve_outcome=self._resolve_write_outcome)
            return journal.buffer.runtime_extensions.get(AGENT_TURN_READY_AT)

    def _refresh_write_outcomes(self, ctx):
        """Persist completed projection receipts under the existing session fence."""
        self._start_outbox_worker()
        try:
            with self._session_mutation_scope(ctx):
                manager = self.get_session_manager()
                buf = manager.get_or_create(ctx.session_id, ctx)
                with buf.session_state_save_lock:
                    with buf.extraction_lock:
                        extensions = buf.runtime_extensions
                        entries = extensions.get(OUTCOMES_KEY, {}).get("entries", {})
                        barrier = extensions.get(AGENT_TURN_PROJECTION_BARRIER)
                        cleared = barrier is not None and self._agent_turn_projection_status(barrier) in {
                            "DONE", "NOT_REQUIRED",
                        }
                        updates = {}
                        for request_id, outcome in entries.items():
                            if needs_projection_refresh(outcome) or (cleared and
                                    barrier["archive_id"] in outcome.get("archive_receipts", {})):
                                resolved = self._resolve_write_outcome(outcome)
                                if resolved != outcome:
                                    updates[request_id] = resolved
                        if not updates and not cleared:
                            return
                        previous = {key: entries[key] for key in updates}
                        entries.update(updates)
                        if cleared:
                            extensions.pop(AGENT_TURN_PROJECTION_BARRIER)
                    if not manager.save_session_state(ctx.session_id, ctx):
                        with buf.extraction_lock:
                            entries.update(previous)
                            if cleared:
                                extensions[AGENT_TURN_PROJECTION_BARRIER] = barrier
                        raise RecoveryNeedsConfirmationError("projection receipt checkpoint was not acknowledged")
        except (SessionMutationBusyError, SessionOperationInProgress):
            return

    def _resolve_write_outcome(self, outcome):
        if not outcome.get("outbox_tracking_complete") or not outcome.get("outbox_events"):
            return projection_outcome(outcome, None)
        try:
            manager = self.get_session_manager()
            fs = manager._get_context_fs() if callable(manager._get_context_fs) else self._get_context_fs()
            store = self._get_outbox_store(fs) if fs is not None else None
            paused = ("PROJECT_GRAPH",) if (_HAS_SQL and isinstance(store, SQLOutboxStore)
                                             and not self._graph_enabled()) else ()
            return projection_outcome(outcome, store, paused_event_types=paused)
        except Exception as exc:
            return normalize_write_result({**outcome, "projection_status": "UNKNOWN",
                                           "request_status": "DEGRADED" if outcome.get("semantic_status") == "DEGRADED"
                                           else "PROJECTING", **error_fields(exc, outcome.get("request_id", ""))})

    def get_write_request_status(self, params: dict) -> dict:
        """Read the owner-scoped durable receipt and its exact projection events."""
        import json

        from core.errors import NodeNotFoundError
        from session.session_state import state_owner_spaces

        session_id = str(params.get("sessionId") or params.get("session_id") or "").strip()
        request_id = extract_client_request_id(params)
        if not session_id or not request_id or len(request_id) > CLIENT_REQUEST_ID_MAX_LENGTH:
            raise ValueError("session_id and client_request_id are required")
        ctx = params.get("_ctx") or self.build_context(params)
        if ctx.session_id != session_id:
            raise ValueError("request context must match its session")
        manager = self.get_session_manager()
        fs = manager._get_context_fs() if callable(manager._get_context_fs) else self._get_context_fs()
        if fs is None:
            raise RecoveryNeedsConfirmationError("durable request state unavailable")
        payload = None
        for uri in (manager._session_state.state_uri(ctx.account_id, session_id),
                    manager._session_state.legacy_state_uri(ctx.account_id, session_id)):
            try:
                node = fs.read_node(uri, ctx)
            except (NodeNotFoundError, FileNotFoundError):
                continue
            if (node.category != "state" or node.owner_space not in state_owner_spaces(ctx.user_id, session_id)
                    or node.metadata.get("owner_user_id") != ctx.user_id
                    or node.metadata.get("owner_agent_id") != ctx.agent_id):
                raise AccessDeniedError(uri, ctx.account_id, "request receipt owner differs")
            payload = json.loads(node.content)
            break
        extensions = (payload or {}).get("runtime_extensions", {})
        receipt = extensions.get(OUTCOMES_KEY, {}).get("entries", {}).get(request_id)
        batch = extensions.get("memory_extraction_recovery", {}).get("batch", {})
        if request_belongs_to_batch(batch, request_id, receipt):
            task = batch.get("retry_task", {})
            lifecycle = batch.get("lifecycle", {})
            failure = lifecycle.get("last_error", {})
            if failure.get("status") not in {"needs_confirmation", "failed"}:
                failure = {}
            if failure:
                state = "NEEDS_CONFIRMATION" if failure["status"] == "needs_confirmation" else "FAILED"
            elif task.get("status") == "needs_confirmation":
                state = "NEEDS_CONFIRMATION"
            else:
                state = "RECOVERING" if task else "RUNNING"
            detail = (failure or task).get("error_detail")
            if (state == "FAILED" and lifecycle.get("kind") == "dispose" and failure.get("retryable")
                    and detail and detail.get("retry_action") == "retry_same_request"):
                detail = {**detail, "retry_action": "retry_dispose"}
            return normalize_write_result({**(receipt or {}), **failure,
                "request_status": state, "request_id": request_id, "retryable": False,
                "source_status": "CHECKPOINTED", "semantic_status": "PENDING",
                "archive_id": batch.get("archive_id"), "accepted": True,
                **({"error_detail": detail} if detail else {})})
        if receipt is not None:
            return self._resolve_write_outcome(receipt)
        return normalize_write_result({"request_status": "UNKNOWN", "request_id": request_id,
                                       "accepted": request_id in (payload or {}).get("completed_request_ids", [])})

    @write_request_contract
    @capture_outbox_events
    @retry_failed_source
    @_after_turn_deadline
    @_attribute_request_usage
    @_guard_session_mutation(policy=_SessionGuardPolicy(
        skip_when=_missing_turn_messages,
        allow_identity_lock_wait_for_sync_requests=True,
    ))
    def after_turn(self, params: dict) -> dict:
        messages = params.get("messages", [])
        if not messages:
            return {"ok": True}

        if self._admission is not None and self._param_bool(params, "forceExtract", "force_extract", default=False):
            # Reject an explicit publication before checkpointing the request.
            # Model work does not hold this permit; the backend checks again at write time.
            with self._admission.content_scope():
                pass

        ctx = params.get("_ctx") or self.build_context(params)
        try:
            self._load_extraction_recovery_before_accumulation(params.get("sessionId", "unknown"), ctx)
        except SessionOperationInProgress:
            raise
        except Exception as exc:
            return {"ok": False, "status": "needs_confirmation", "retryable": False,
                    "error": "durable extraction state unavailable: " + str(exc)}

        client_request_id = extract_client_request_id(params, max_length=CLIENT_REQUEST_ID_MAX_LENGTH)
        if not client_request_id:
            return self._after_turn(params)

        buf = self.get_session_manager().get_or_create(
            params.get("sessionId", "unknown"),
            ctx=ctx,
        )
        claim_status = buf.claim_request(client_request_id)
        if claim_status == "processing":
            batch = buf.runtime_extensions.get("memory_extraction_recovery", {}).get("batch", {})
            if batch.get("client_request_id") == client_request_id:
                return {"ok": True, "status": "processing", "client_request_id": client_request_id,
                        "request_status": "RUNNING", "source_status": "CHECKPOINTED", "accepted": True}
            return {
                "ok": False,
                "status": "request_in_progress",
                "request_status": "FAILED",
                "accepted": False,
                "http_status": 409,
                "error_detail": {"code": "WRITE_REQUEST_IN_PROGRESS", "component": "memory",
                                 "request_id": client_request_id, "retry_action": "retry_same_request"},
                "retryable": True,
                "client_request_id": client_request_id,
            }

        try:
            force_extract = self._param_bool(params, "forceExtract", "force_extract", default=False)
            for _ in range(2 if force_extract else 1):
                result = self._after_turn(params)
                if not (result.get("ok", True) and result.get("status") == "accumulating"):
                    break
        except Exception:
            buf.release_request(client_request_id)
            raise
        if result.get("ok", True) is False or result.get("status") == "queued":
            buf.release_request(client_request_id)
        return result

    def _after_turn(self, params: dict) -> dict:
        """Keep governance, thresholding, and extraction dispatch cleanup-safe."""
        if self._tool_result_externalizer is None:
            return self._after_turn_impl(params)
        messages = params.get("messages", [])
        if not messages:
            return self._after_turn_impl(params)
        session_id = params.get("sessionId", "unknown")
        ctx = params.get("_ctx") or self.build_context(params)
        buf = self.get_session_manager().begin_managed_operation(session_id, ctx)
        try:
            if params.get("_ctx") is None:
                params = {**params, "_ctx": ctx}
            return self._after_turn_impl(params)
        finally:
            buf.end_operation()

    def _after_turn_impl(self, params: dict) -> dict:
        """Reserve ordinary source preparation without serializing ordinary turns."""
        if not params.get("messages"):
            return self._after_turn_source_impl(params)
        session_id = params.get("sessionId", "unknown")
        ctx = params.get("_ctx") or self.build_context(params)
        buf = self.get_session_manager().get_or_create(session_id, ctx=ctx)
        with buf.extraction_lock:
            if buf.lifecycle_prepare_in_progress:
                return {"ok": False, "status": "processing", "retryable": True,
                        "reason": "lifecycle_preparing",
                        **error_fields(SessionOperationInProgress(conflict_type="lifecycle_preparing", retryable=True),
                                       safe_client_request_id(params))}
            if lifecycle_kind(buf) is not None:
                return {"ok": False, "status": "needs_confirmation", "retryable": False,
                        "error": "resume the pending lifecycle batch before after_turn"}
            buf.ordinary_turns_in_progress += 1
        try:
            return self._after_turn_source_impl(params)
        finally:
            with buf.extraction_lock:
                buf.ordinary_turns_in_progress -= 1

    def _after_turn_source_impl(self, params: dict) -> dict:
        """Unified write entry point: accumulate session buffer + extract memories.

        Step 1 (every turn): add new messages to session buffer (lightweight).
        Step 2 (threshold reached): extract memories via LLM → write to AGFS →
              drain outbox (embed + upsert vector index) → commit session archive.
        """
        session_id = params.get("sessionId", "unknown")
        messages = params.get("messages", [])
        if not messages:
            return {"ok": True}

        ctx = params.get("_ctx") or self.build_context(params)
        client_request_id = extract_client_request_id(params, max_length=CLIENT_REQUEST_ID_MAX_LENGTH)
        async_capture = params.get("wait") is False and bool(client_request_id)
        automatic_card_identity = (self._cfg.card_format_enabled or self._cfg.node_processing_enabled) and not client_request_id
        if automatic_card_identity:
            client_request_id = "card-" + uuid4().hex
            params = {**params, "clientRequestId": client_request_id}
        pre_prompt_count = _bounded_message_count(
            params.get("prePromptMessageCount", 0),
            len(messages),
        )
        if (
            self._tool_result_externalizer is None
            and not client_request_id
            and not messages[pre_prompt_count:]
        ):
            return {"ok": True, "status": "no_new_messages"}

        mgr = self.get_session_manager()
        buf = mgr.get_or_create(session_id, ctx=ctx)

        if lifecycle_kind(buf) is not None:
            return {"ok": False, "status": "needs_confirmation", "retryable": False,
                    "error": "resume the pending lifecycle batch before after_turn"}

        from service.api import MemoryWriteAPI as _CheckpointWriteAPI

        def _save_idempotency_state() -> bool:
            if (
                not async_capture and self._tool_result_externalizer is None
                and not getattr(self._cfg, "session_state_bridge_enabled", True)
                and not isinstance(self._write_api, _CheckpointWriteAPI)
            ):
                return True
            return mgr.save_session_state(session_id, ctx)

        request_source_ids = set()
        completed_outcome = {}

        def _complete_request(result: dict) -> dict:
            live_plans = {(plan.get("action"), plan.get("target_uri")): plan
                          for plan in result.get("plans", [])}
            if client_request_id and result.get("ok", True):
                previous_completed = list(buf.completed_request_ids)
                previous_outcomes = deepcopy(buf.runtime_extensions.get(OUTCOMES_KEY))
                receipt = buf.runtime_extensions.get(OUTCOMES_KEY, {}).get("entries", {}).get(client_request_id)
                if receipt is None:
                    receipt = {"request_id": client_request_id, "request_status": "ACCEPTED",
                               "source_status": "BUFFERED", "semantic_status": "PENDING",
                               "projection_status": "UNKNOWN", "accepted": True,
                               "source_message_ids": sorted(request_source_ids)}
                buf.mark_request_completed(client_request_id)
                receipt = store_outcome(buf, client_request_id, receipt,
                                        resolve_outcome=self._resolve_write_outcome)
                result["client_request_id"] = client_request_id
                if not _save_idempotency_state():
                    buf.completed_request_ids = previous_completed
                    if previous_outcomes is None:
                        buf.runtime_extensions.pop(OUTCOMES_KEY, None)
                    else:
                        buf.runtime_extensions[OUTCOMES_KEY] = previous_outcomes
                    return {
                        "ok": False,
                        "status": "failed",
                        "error": "idempotency state unavailable",
                        "retryable": True,
                        "client_request_id": client_request_id,
                    }
                buf.release_request(client_request_id)
                result.update(deepcopy(receipt))
            elif completed_outcome and request_source_ids <= archive_snapshot_ids:
                result.update(completed_outcome)
            elif completed_outcome:
                result.update(status="accumulating", request_status="ACCEPTED",
                              source_status="BUFFERED", semantic_status="PENDING")
            if live_plans and "plans" in result:
                result["plans"] = [live_plans.get((plan.get("action"), plan.get("target_uri")), plan)
                                   for plan in result["plans"]]
            result.pop("fast_partial", None)
            if result.get("semantic_status") == "PARTIAL":
                result.pop("degraded", None)
            return result
        governance_fallback_token = params.get(
            "toolResultGovernanceFallbackToken"
        )
        governance_fallback_original = bool(governance_fallback_token)
        if governance_fallback_original and (
            self._tool_result_externalizer is None
            or not self._tool_result_governance.validate_fallback_token(
                governance_fallback_token,
                params,
                ctx,
                session_id,
            )
        ):
            raise ValueError("invalid tool-result governance fallback token")

        pending = buf.runtime_extensions.get("memory_extraction_recovery", {}).get("batch", {})
        pending_request_retry = bool(client_request_id and pending.get("client_request_id") == client_request_id)
        accepted_receipt = (read_extraction_receipt(buf, ctx, client_request_id, include_accepted=True)
                            if not async_capture and client_request_id and self._param_bool(
                                params, "forceExtract", "force_extract", default=False) else None)
        accepted_retry = accepted_receipt is not None and accepted_receipt.get("status") == "accepted"
        if accepted_retry:
            request_source_ids.update(accepted_receipt["message_ids"])
        if (client_request_id and buf.request_completed(client_request_id)
                and (async_capture or not (pending_request_retry or accepted_retry))):
            if not _save_idempotency_state():
                return {
                    "ok": False,
                    "status": "failed",
                    "error": "idempotency state unavailable",
                    "retryable": True,
                    "client_request_id": client_request_id,
                }
            buf.release_request(client_request_id)
            return {
                "ok": True,
                "status": "duplicate",
                "client_request_id": client_request_id,
                **deepcopy(buf.runtime_extensions.get(OUTCOMES_KEY, {}).get("entries", {}).get(client_request_id, {})),
            }

        after_turn_governance = None
        if pending_request_retry and (is_frozen_source_retry(ctx, pending) or accepted_retry):
            new_messages = deepcopy(pending["request_messages"])
        elif accepted_retry:
            new_messages = [asdict(message) for message in buf.messages if message.id in request_source_ids]
        elif self._tool_result_governance is not None:
            after_turn_governance = self._tool_result_governance.prepare_after_turn(
                params,
                messages,
                pre_prompt_count=pre_prompt_count,
                ctx=ctx,
                session_id=session_id,
            )
            params = after_turn_governance.params
            new_messages = after_turn_governance.new_messages
        else:
            new_messages = messages[pre_prompt_count:]
        if (pending_request_retry and not new_messages and after_turn_governance is not None
                and after_turn_governance.semantic_messages is not None):
            new_messages = after_turn_governance.semantic_messages
        if pending_request_retry and pending.get("request_messages") != new_messages:
            return {"ok": False, "status": "needs_confirmation", "retryable": False,
                    "error": "the pending request source messages changed"}

        if _ambiguous_pending_replay(pending, new_messages, client_request_id):
            return {"ok": False, "status": "needs_confirmation", "retryable": False,
                    "error": "a stable source ID is required to distinguish a pending replay from a new message"}
        if not new_messages:
            if after_turn_governance is not None and after_turn_governance.ledger_registration is not None:
                source_ids = after_turn_governance.ledger_registration.source_ids
                request_source_ids.update(message.id for message in buf.messages if message.id in source_ids)
            return _complete_request({"ok": True, "status": "no_new_messages"})

        request_session_time = None
        for msg in new_messages:
            created_at = msg.get("created_at") if isinstance(msg, dict) else getattr(msg, "created_at", None)
            request_session_time = _parse_session_time(created_at)
            if request_session_time is not None:
                break

        # Threshold comes from unified config first; env fallback is handled by OgMemConfig.
        threshold = _positive_int(getattr(self._cfg, "after_turn_threshold", 400), 400)

        # Step 1: Accumulate in session buffer (lightweight, every turn)
        # Dedup: skip messages already written by ingest()
        from extraction.tool_collector import update_buffer_stats
        governance_result = None
        if after_turn_governance is not None and not pending_request_retry:
            governance_result = self._tool_result_governance.persist_after_turn(
                after_turn_governance,
                buf=buf,
                ctx=ctx,
                session_id=session_id,
            )
            request_source_ids.update(governance_result.source_message_ids)
        elif not pending_request_retry and not accepted_retry:
            # Snapshot buffer tail once to avoid TOCTOU race with concurrent ingest().
            buf_snapshot = list(buf.messages[-len(new_messages):]) if buf.messages else []
            for index, msg in enumerate(new_messages):
                role = msg.get("role", "user")
                content_raw = msg.get("content", "")
                parsed = extract_content_and_tool_calls(content_raw)
                content = parsed["text"]
                message_id = msg.get("id") or (request_message_id(ctx, client_request_id, index)
                                              if client_request_id else None)
                if content and buf_snapshot and not msg.get("id"):
                    for existing in buf_snapshot:
                        if (existing.id not in buf.pending_extraction_ids()
                                and (existing.id in buf.ingest_handoff_ids
                                     or not existing.id.startswith("msg_request_"))
                                and existing.role == role and existing.content == content):
                            buf.ingest_handoff_ids.discard(existing.id)
                            request_source_ids.add(existing.id)
                            buf_snapshot.remove(existing)
                            content = None
                            break
                if content:
                    created_at = (
                        msg.get("created_at")
                        if isinstance(msg, dict)
                        else getattr(msg, "created_at", None)
                    )
                    added = mgr.add_message(
                        session_id,
                        role,
                        content,
                        ctx,
                        created_at=created_at,
                        message_id=message_id,
                    )
                    buf.ingest_handoff_ids.discard(added["message_id"])
                    request_source_ids.add(added["message_id"])
                if parsed["tool_calls"]:
                    update_buffer_stats(
                        buf.usage_stats,
                        parsed["tool_calls"],
                        session_id=session_id,
                    )

        if governance_result is not None and governance_result.failed:
            return {
                "ok": False,
                "status": "tool_result_governance_pending",
                "retryable": True,
                "toolResultGovernanceFallbackToken": governance_result.fallback_token,
            }

        # Check pending_tokens
        session = mgr.get_session(session_id, ctx)
        pending_tokens = session.get("pending_tokens", 0)
        force_extract = self._param_bool(
            params, "forceExtract", "force_extract", default=False
        )

        if async_capture:
            frozen_ids = set(pending.get("message_ids", ()))
            waiting = [message for message in buf.messages if message.id not in frozen_ids]
            ready = bool(waiting) and (force_extract or sum(m.estimated_tokens for m in waiting) >= threshold)
            previous = buf.runtime_extensions.get(AGENT_TURN_PENDING)
            ready_at_ms = buf.runtime_extensions.get(AGENT_TURN_READY_AT)
            previous_ready_at_ms = ready_at_ms
            if ready and self.get_write_api() is None:
                return {"ok": False, "status": "failed", "retryable": True,
                        "error": "write API unavailable for asynchronous extraction"}
            if ready:
                _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_WRITE)
                buf.runtime_extensions[AGENT_TURN_PENDING] = client_request_id
                if ready_at_ms is None:
                    ready_at_ms = time_ns() // 1_000_000
                    buf.runtime_extensions[AGENT_TURN_READY_AT] = ready_at_ms
            receipt = _complete_request({"ok": True, "status": "accumulating", "pending_tokens": pending_tokens})
            if not receipt.get("ok"):
                if previous is None:
                    buf.runtime_extensions.pop(AGENT_TURN_PENDING, None)
                else:
                    buf.runtime_extensions[AGENT_TURN_PENDING] = previous
                if previous_ready_at_ms is None:
                    buf.runtime_extensions.pop(AGENT_TURN_READY_AT, None)
            elif ready:
                self._extraction_retry.wake_pending_agent_turn(ctx, ready_at_ms)
            return receipt

        if (pending.get("agent_async") or buf.runtime_extensions.get(AGENT_TURN_PENDING)
                or self._agent_turn_projection_blocks(buf)):
            return {"ok": False, "status": "processing", "retryable": True,
                    "error": "asynchronous extraction is processing this session"}

        if pending_tokens < threshold and not force_extract and not buf.pending_extraction_ids():
            return _complete_request(
                {"ok": True, "status": "accumulating", "pending_tokens": pending_tokens,
                 "source_status": "BUFFERED", "semantic_status": "PENDING"}
            )

        # Step 2: Threshold reached → extract memories + write + index + archive
        check_deadline()
        if not source_only_reason():
            _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_WRITE)
        write_api = self.get_write_api()
        if write_api is None:
            logger.warning("after_turn: write API unavailable, session commit only")
            result = mgr.commit(
                session_id, ctx, wait=bool(client_request_id),
                **_archive_billing_options(self, ctx, "after_turn"),
            )
            return _complete_request({"ok": True, **result})

        checkpoint_enabled = isinstance(write_api, _CheckpointWriteAPI)
        if checkpoint_enabled:
            mgr.enable_extraction_recovery(session_id, ctx, write_api._fs)
            if client_request_id and buf.request_completed(client_request_id) and not accepted_retry:
                return _complete_request({"ok": True, "status": "duplicate"})

        # Extract candidates → filter → write to AGFS → create OutboxEvents
        # Use INCREMENTAL messages (after watermark) + extraction summary
        buf = mgr.get_or_create(session_id, ctx=ctx)
        extraction_run_id = uuid4().hex[:12]
        extraction_claim = buf.claim_incremental_extraction()
        extraction_in_progress_before = extraction_claim["extraction_in_progress_before"]
        incremental = extraction_claim["incremental"]
        if not incremental:
            if extraction_in_progress_before:
                return _complete_request({
                    "ok": False,
                    "status": "processing",
                    "retryable": True,
                    "pending_tokens": pending_tokens,
                    "client_request_id": client_request_id,
                })
            return _complete_request(
                {
                    "ok": True,
                    "status": "no_new_messages",
                    "pending_tokens": pending_tokens,
                }
            )

        try:
            extraction_state = self._build_incremental_extraction_state(
                buf,
                incremental=incremental,
            )
            check_deadline()
        except Exception:
            buf.rewind_watermark_to_ids({message.id for message in incremental})
            if extraction_claim["extraction_started"]:
                buf.end_extraction()
            raise
        archive_snapshot = list(incremental)
        archive_snapshot_ids = {m.id for m in archive_snapshot}
        extraction_messages = extraction_state["messages"]
        original_extraction_watermark = extraction_claim["original_watermark"]

        # Pre-generate archive_id so extraction and commit_snapshot share the
        # same provenance link. commit_session auto-generates when archive_id
        # is None, but after_turn must pass it explicitly across both calls.
        from session.session_manager import generate_archive_id
        archive_id = generate_archive_id()
        extraction_journal = None
        if checkpoint_enabled:
            try:
                extraction_journal = ExtractionBatchJournal(
                    mgr, buf, ctx, archive_snapshot, archive_id=archive_id,
                    messages=extraction_messages,
                    session_time=extraction_state["session_time"] or request_session_time,
                    session_summary=extraction_claim["extraction_summary"],
                    tool_stats_text=extraction_state["tool_stats_text"],
                    client_request_id=client_request_id or "extraction-retry-" + archive_id,
                    request_messages=new_messages,
                    request_source_ids=sorted(request_source_ids),
                    extraction_config=self._new_extraction_config(buf))
                archive_id = extraction_journal.batch["archive_id"]
                if not extraction_journal.batch.get("client_request_id"):
                    extraction_journal.mutate(lambda batch: batch.update(
                        client_request_id="extraction-retry-" + archive_id))
            except Exception as exc:
                buf.rewind_watermark_to_ids(archive_snapshot_ids)
                if extraction_claim["extraction_started"]:
                    buf.end_extraction()
                return {"ok": False, "status": "needs_confirmation" if isinstance(exc, RecoveryNeedsConfirmationError) else "failed",
                        "error": str(exc), "retryable": not isinstance(exc, RecoveryNeedsConfirmationError)}

        if (extraction_journal is not None
                and extraction_journal.extraction_engine == "deterministic"):
            # The frozen deterministic input includes assistant evidence even
            # when the legacy LLM input has no extractable messages.
            extraction_messages = extraction_journal.batch["messages"]

        write_billing_ctx = copy_billing_context(ctx, stage="after_turn")

        def _finish_archived_batch(write_result=None):
            _service_billing_record(
                self, meter_key=MeterKey.OP_MEMORY_WRITE, stage="after_turn", ctx=write_billing_ctx or ctx,
                input_units=_billing_messages_chars(extraction_messages or archive_snapshot), unit_name="chars",
                idempotency_key=f"after_turn:{archive_id}",
            )
            write_result = write_result or {}
            if extraction_journal is not None:
                completed_outcome.update(extraction_journal.finish(
                    outcome=self._archived_extraction_outcome(write_result, extraction_journal_request_id),
                    resolve_outcome=self._resolve_write_outcome,
                    current_request_id=client_request_id, current_source_ids=request_source_ids))
                return len(archive_snapshot)
            removed = buf.remove_messages_by_id(archive_snapshot_ids)
            if removed:
                mgr.save_session_state(session_id, ctx)
            return removed

        def _completion_status():
            if extraction_journal is not None and request_source_ids - archive_snapshot_ids:
                return "accumulating"
            return "completed"

        extraction_journal_request_id = (extraction_journal.batch.get("client_request_id", "")
                                         if extraction_journal is not None else client_request_id)

        def _rewind_failed_archive_watermark() -> bool:
            rewound = buf.rewind_watermark_to_ids(archive_snapshot_ids)
            if not rewound:
                buf.extraction_watermark = min(original_extraction_watermark, len(buf.messages))
            return rewound

        logger.info(
            "after_turn extraction scheduled: run=%s session=%s "
            "pending_tokens=%d buffer_len=%d watermark=%d incremental=%d "
            "extractable=%d active_extractions=%d",
            extraction_run_id,
            session_id[:8],
            pending_tokens,
            len(buf.messages),
            original_extraction_watermark,
            len(incremental),
            len(extraction_messages),
            getattr(buf, "extraction_active_count", 0),
        )
        if extraction_in_progress_before:
            logger.warning(
                "after_turn overlapping extraction detected: run=%s session=%s "
                "buffer_len=%d watermark=%d active_extractions=%d",
                extraction_run_id,
                session_id[:8],
                len(buf.messages),
                buf.extraction_watermark,
                getattr(buf, "extraction_active_count", 0),
            )
        if not extraction_messages:
            try:
                check_deadline()
                with mgr.parallel_archive_compression(
                    archive_snapshot, session_id, ctx, extraction_journal, archive_id=archive_id,
                ) as compression_work:
                    drain_stats = self.drain_outbox_sync(account_id=ctx.account_id)
                    check_deadline()
                commit_result = mgr.commit_snapshot(
                    session_id, archive_snapshot, ctx, wait=True, archive_id=archive_id,
                    compression_work=compression_work, compression_checkpoint=extraction_journal)
            except OperationDeadlineExceededError:
                _rewind_failed_archive_watermark()
                if extraction_claim["extraction_started"]:
                    buf.end_extraction()
                raise
            removed = 0
            if commit_result.get("archived"):
                removed = _finish_archived_batch()
            logger.info(
                "after_turn no-extractable snapshot commit: run=%s session=%s "
                "archived=%s removed=%d reason=%s",
                extraction_run_id,
                session_id[:8],
                commit_result.get("archived"),
                removed,
                commit_result.get("reason", ""),
            )
            if commit_result.get("status") in {"failed", "needs_confirmation"}:
                rewound = _rewind_failed_archive_watermark()
                logger.error(
                    "after_turn no-extractable snapshot commit failed: "
                    "run=%s session=%s rewound=%s error=%s",
                    extraction_run_id,
                    session_id[:8],
                    rewound,
                    commit_result.get("error", "archive commit failed"),
                )
                return {
                    "ok": False,
                    "status": commit_result.get("status", "failed"),
                    "error": commit_result.get("error", "archive commit failed"),
                    "drain": drain_stats,
                    "commit": commit_result,
                    "extraction_run_id": extraction_run_id,
                }
            return _complete_request(
                {
                    "ok": True,
                    "status": ("accumulating" if _completion_status() == "accumulating"
                               else "no_extractable_messages"),
                    "drain": drain_stats,
                    "commit": commit_result,
                    "extraction_run_id": extraction_run_id,
                }
            )

        # Keep the upstream async after_turn behavior, but source extraction
        # inputs from the shared incremental-state helper so after_turn and
        # prepare_compaction operate on the same delta semantics.
        tool_stats_text = extraction_state["tool_stats_text"]
        session_time = extraction_state["session_time"] or request_session_time
        extraction_watermark = original_extraction_watermark
        extraction_summary = extraction_claim["extraction_summary"]

        import time as _time

        def _background_extract_write():
            start_time = _time.monotonic()
            try:
                _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_WRITE)
                with mgr.parallel_archive_compression(
                    archive_snapshot, session_id, ctx, extraction_journal, archive_id=archive_id,
                ) as compression_work:
                    write_result = self._chunk_and_extract(
                        messages=extraction_messages,
                        write_api=write_api,
                        ctx=ctx,
                        session_time=session_time,
                        session_summary=extraction_summary,
                        tool_stats_text=tool_stats_text,
                        extraction_run_id=extraction_run_id,
                        session_id=session_id,
                        archive_id=archive_id,
                        extraction_journal=extraction_journal,
                    )
                if self._write_result_has_failures(write_result):
                    raise RuntimeError("memory extraction write failed")
                self._invalidate_identity_cache_if_profile_written(session_id, write_result)
                elapsed_ms = int((_time.monotonic() - start_time) * 1000)
                logger.info(
                    "after_turn background extraction writes ready: run=%s session=%s "
                    "extracted=%d filtered=%d writes=%d skipped=%d failed=%d "
                    "watermark=%d->%d buffer_len_now=%d elapsed_ms=%d",
                    extraction_run_id,
                    session_id[:8],
                    write_result.get("candidates_extracted", 0),
                    write_result.get("candidates_filtered", 0),
                    write_result.get("writes_completed", 0),
                    write_result.get("writes_skipped", 0),
                    write_result.get("writes_failed", 0),
                    extraction_watermark,
                    buf.extraction_watermark,
                    len(buf.messages),
                    elapsed_ms,
                )
                if write_result.get("candidates_extracted", 0) == 0:
                    logger.warning(
                        "after_turn zero-candidate diagnostic: run=%s session=%s "
                        "extractable=%d extraction_diag=%s write_result_keys=%s",
                        extraction_run_id,
                        session_id[:8],
                        len(extraction_messages),
                        _message_diag(extraction_messages),
                        sorted(write_result.keys()),
                    )

                if write_result.get("candidates_extracted", 0) > 0:
                    buf.extraction_summary = _update_extraction_summary(
                        buf.extraction_summary, write_result
                    )

                try:
                    self._async_drain(account_id=ctx.account_id)
                except Exception as exc:
                    logger.warning("outbox_drain failed after background extract: %s", exc)

                commit_result = mgr.commit_snapshot(
                    session_id, archive_snapshot, ctx, wait=True, archive_id=archive_id,
                    compression_work=compression_work, compression_checkpoint=extraction_journal)
                removed = 0
                if commit_result.get("status") in {"failed", "needs_confirmation"}:
                    rewound = _rewind_failed_archive_watermark()
                    logger.error(
                        "after_turn background snapshot commit failed: "
                        "run=%s session=%s rewound=%s error=%s",
                        extraction_run_id,
                        session_id[:8],
                        rewound,
                        commit_result.get("error", "archive commit failed"),
                    )
                elif commit_result.get("archived"):
                    removed = _finish_archived_batch(write_result)
                logger.info(
                    "after_turn background snapshot commit done: run=%s session=%s "
                    "archived=%s reason=%s removed=%d buffer_len=%d watermark=%d",
                    extraction_run_id,
                    session_id[:8],
                    commit_result.get("archived"),
                    commit_result.get("reason", ""),
                    removed,
                    len(buf.messages),
                    buf.extraction_watermark,
                )
                if commit_result.get("status") == "completed" and commit_result.get("archived"):
                    _complete_request({"ok": True, "status": "completed"})
                    # Bench clients use this marker as a completion barrier.
                    # Emitting it before commit_snapshot could announce
                    # success even when durable session archival later failed.
                    logger.info(
                        "after_turn background extract done: run=%s session=%s "
                        "extracted=%d writes=%d archived=%s elapsed_ms=%d",
                        extraction_run_id,
                        session_id[:8],
                        write_result.get("candidates_extracted", 0),
                        write_result.get("writes_completed", 0),
                        commit_result.get("archived"),
                        int((_time.monotonic() - start_time) * 1000),
                    )
            except QuotaExceededError:
                _rewind_failed_archive_watermark()
                raise
            except Exception as exc:
                rewound = buf.rewind_watermark_to_ids(archive_snapshot_ids)
                logger.error(
                    "after_turn background extract failed for run=%s session=%s "
                    "rewound=%s: %s",
                    extraction_run_id, session_id[:8], rewound, exc, exc_info=True,
                )
                if (isinstance(exc, (ExtractionIncompleteError, ToolCallProtocolError, SessionMutationBusyError))
                        and not isinstance(exc, OperationDeadlineExceededError)):
                    self._extraction_retry.register_background_failure(ctx, extraction_journal, exc)
            finally:
                buf.end_extraction()

        @capture_outbox_events
        @self._migration_background
        def _background_owned():
            """The child acquires its own connection after the HTTP handoff."""
            nonlocal extraction_journal
            ran = False
            try:
                with self._session_mutation_scope(ctx) as guard:
                    if guard is not None and extraction_journal is not None:
                        latest = buf.runtime_extensions.get("memory_extraction_recovery", {}).get("batch", {})
                        if latest.get("archive_id") != archive_id:
                            if archive_snapshot_ids.intersection(message.id for message in buf.messages):
                                raise RecoveryNeedsConfirmationError("the scheduled source batch changed")
                            # Another fenced worker durably finished the original source.
                            return
                    if extraction_journal is not None:
                        extraction_journal = ExtractionBatchJournal.resume(mgr, buf, ctx)
                    ran = True
                    _background_extract_write()
                if guard is not None and guard.post_commit_drain:
                    self._async_drain(account_id=ctx.account_id)
            except Exception as exc:
                if not isinstance(exc, QuotaExceededError):
                    logger.error("fenced background extraction stopped session=%s: %s", session_id[:8], exc)
                self._extraction_retry.wake(ctx, pending_task or {})
            finally:
                if not ran:
                    buf.end_extraction()

        def _extract_synchronously():
            try:
                recovering_source = (extraction_journal is not None
                                     and is_frozen_source_retry(ctx, extraction_journal.batch))
                check_deadline()
                with mgr.parallel_archive_compression(
                    archive_snapshot, session_id, ctx, extraction_journal, archive_id=archive_id,
                ) as compression_work:
                    write_result = self._chunk_and_extract(
                        messages=extraction_messages,
                        write_api=write_api,
                        ctx=ctx,
                        session_time=session_time,
                        session_summary=extraction_summary,
                        tool_stats_text=tool_stats_text,
                        extraction_run_id=extraction_run_id,
                        session_id=session_id,
                        archive_id=archive_id,
                        extraction_journal=extraction_journal,
                    )
                if self._write_result_has_failures(write_result):
                    rewound = _rewind_failed_archive_watermark()
                    logger.error(
                        "after_turn wait extraction write failed: "
                        "run=%s session=%s rewound=%s write_result=%s",
                        extraction_run_id,
                        session_id[:8],
                        rewound,
                        write_result,
                    )
                    return {
                        **write_result,
                        "ok": False,
                        "status": "failed",
                        "error": "memory extraction write failed",
                        "retryable": (extraction_journal is not None
                                      and extraction_journal.has_retryable_write_failure()),
                        "commit": None,
                        "extraction_run_id": extraction_run_id,
                    }
                self._invalidate_identity_cache_if_profile_written(session_id, write_result)
                if write_result.get("candidates_extracted", 0) > 0:
                    buf.extraction_summary = _update_extraction_summary(
                        buf.extraction_summary, write_result
                    )
                check_deadline()
                drain_stats = self.drain_outbox_sync(account_id=ctx.account_id)
                check_deadline()
                commit_result = mgr.commit_snapshot(
                    session_id,
                    archive_snapshot,
                    ctx,
                    wait=True,
                    archive_id=archive_id,
                    compression_work=compression_work,
                    compression_checkpoint=extraction_journal,
                )
                if commit_result.get("status") in {"failed", "needs_confirmation"}:
                    rewound = _rewind_failed_archive_watermark()
                    logger.error(
                        "after_turn wait snapshot commit failed: "
                        "run=%s session=%s rewound=%s error=%s",
                        extraction_run_id,
                        session_id[:8],
                        rewound,
                        commit_result.get("error", "archive commit failed"),
                    )
                    return {
                        **write_result,
                        "ok": False,
                        "status": commit_result["status"],
                        "retryable": commit_result.get("retryable", False),
                        "error": commit_result.get("error", "archive commit failed"),
                        "drain": drain_stats,
                        "commit": commit_result,
                        "extraction_run_id": extraction_run_id,
                    }
                if commit_result.get("archived"):
                    _finish_archived_batch(write_result)
                result = _complete_request(
                    {
                        "ok": True,
                        **write_result,
                        "status": _completion_status(),
                        "extraction_run_id": extraction_run_id,
                        "drain": drain_stats,
                        "commit": commit_result,
                    }
                )
                if result.get("status") == "completed" and recovering_source:
                    logger.info(
                        "after_turn background extract done: run=%s session=%s "
                        "archive=%s request=%s extracted=%d writes=%d archived=%s recovery=true",
                        extraction_run_id, session_id[:8], archive_id,
                        extraction_journal_request_id,
                        write_result.get("candidates_extracted", 0),
                        write_result.get("writes_completed", 0), commit_result.get("archived"),
                    )
                return result
            except Exception as exc:
                rewound = _rewind_failed_archive_watermark()
                if (isinstance(exc, SessionMutationBusyError) and extraction_journal is not None
                        and is_frozen_source_retry(ctx, extraction_journal.batch)):
                    return {"ok": False, "status": "processing", "retryable": True,
                            "error": str(exc), "extraction_run_id": extraction_run_id}
                queued = self._queue_extraction_recovery(
                    ctx, exc, archive_id=archive_id, client_request_id=extraction_journal_request_id)
                if queued is not None:
                    return {**queued, "extraction_run_id": extraction_run_id}
                logger.error(
                    "after_turn wait extraction failed for run=%s session=%s "
                    "rewound=%s: %s",
                    extraction_run_id,
                    session_id[:8],
                    rewound,
                    exc,
                    exc_info=True,
                )
                return {
                    "ok": False,
                    "status": "needs_confirmation" if isinstance(exc, (RecoveryNeedsConfirmationError, WriteOutcomeUnknownError)) else "failed",
                    "error": str(exc),
                    "retryable": not isinstance(exc, (RecoveryNeedsConfirmationError, WriteOutcomeUnknownError)),
                    "extraction_run_id": extraction_run_id,
                    "failure_kind": ("memory_card_format" if isinstance(exc, MemoryCardFormatError) else
                                     "llm_transient" if isinstance(exc, LLMTransientError) else ""),
                    **error_fields(exc, extraction_journal_request_id),
                }
            finally:
                buf.end_extraction()

        if (client_request_id and not automatic_card_identity) or self._param_bool(params, "wait", "wait", default=False):
            result = _extract_synchronously()
            if result.get("ok") is False and extraction_journal is not None:
                result.update(extraction_archive_id=archive_id,
                              client_request_id=extraction_journal_request_id)
            return result

        try:
            pending_task = self._extraction_retry.register_pending_source(ctx, extraction_journal)
            if extraction_journal is not None:
                extraction_journal_request_id = extraction_journal.batch.get("client_request_id", "")
        except Exception as exc:
            _rewind_failed_archive_watermark()
            buf.end_extraction()
            logger.exception("Cannot register background extraction session=%s", session_id[:8])
            return {"ok": False, "status": "failed", "retryable": True, "error": str(exc),
                    "extraction_archive_id": archive_id, "client_request_id": extraction_journal_request_id}
        try:
            self._launch_migration_background(
                target=lambda: _run_with_usage_scope(
                    ctx, _background_owned, billing_ctx=write_billing_ctx, stage="after_turn", transport="worker",
                ),
                name=f"extract-{session_id[:8]}",
            )
        except Exception as exc:
            logger.error(
                "Failed to spawn background extract thread: run=%s session=%s %s",
                extraction_run_id,
                session_id[:8],
                exc,
                exc_info=True,
            )
            return _extract_synchronously()

        return {"ok": True, "status": "processing", "extraction_run_id": extraction_run_id,
                "request_id": extraction_journal_request_id}

    @_attribute_request_usage
    @_guard_session_mutation(policy=_SessionGuardPolicy(skip_when=_missing_turn_messages))
    def ingest(self, params: dict) -> dict:
        """Ingest messages into the session buffer.

        Writes messages to the session buffer so that compact() can find data
        even when called before after_turn().  after_turn() will deduplicate
        messages already written here.
        """
        session_id = params.get("sessionId", "unknown")
        messages = params.get("messages", [])
        if (
            self._tool_result_externalizer is not None
            and not messages
            and isinstance(params.get("message"), dict)
        ):
            messages = [params["message"]]
        if not messages:
            return {"ingested": True}
        ctx = params.get("_ctx") or self.build_context(params)
        try:
            self._load_extraction_recovery_before_accumulation(session_id, ctx)
        except SessionOperationInProgress:
            raise
        except Exception as exc:
            return {"ok": False, "ingested": False, "status": "needs_confirmation", "retryable": False,
                    "error": "durable extraction state unavailable: " + str(exc)}
        mgr = self.get_session_manager()
        buf = mgr.get_or_create(session_id, ctx=ctx)
        with buf.extraction_lock:
            if buf.lifecycle_prepare_in_progress:
                return {"ok": False, "ingested": False, "status": "processing", "retryable": True,
                        "reason": "lifecycle_preparing"}
            if lifecycle_kind(buf) is not None:
                return {"ok": False, "ingested": False, "status": "needs_confirmation", "retryable": False,
                        "error": "resume the pending lifecycle batch before ingest"}
            buf.begin_operation()
            buf.ordinary_turns_in_progress += 1
        try:
            return self._ingest_source_impl(params, messages, ctx, session_id, mgr)
        finally:
            with buf.extraction_lock:
                buf.ordinary_turns_in_progress -= 1
                buf.end_operation()

    def _ingest_source_impl(self, params, messages, ctx, session_id, mgr):
        if self._tool_result_governance is not None:
            return self._tool_result_governance.defer_user_message_ingest(
                params,
                messages,
                ctx=ctx,
                session_id=session_id,
            )
        if self._tool_result_externalizer is None:
            client_request_id = extract_client_request_id(params, max_length=CLIENT_REQUEST_ID_MAX_LENGTH)
            buf = mgr.get_or_create(session_id, ctx=ctx)
            pending = buf.runtime_extensions.get("memory_extraction_recovery", {}).get("batch", {})
            if client_request_id and pending.get("client_request_id") == client_request_id:
                if pending.get("request_messages") == messages:
                    return {"ingested": True, "count": 0}
                return {"ok": False, "ingested": False, "status": "needs_confirmation", "retryable": False,
                        "error": "the pending request source messages changed"}
            if _ambiguous_pending_replay(pending, messages, client_request_id):
                return {"ok": False, "ingested": False, "status": "needs_confirmation", "retryable": False,
                        "error": "ingest requires a stable source ID to distinguish a pending replay from a new message"}
            count = 0
            for index, msg in enumerate(messages):
                role = msg.get("role", "user") if isinstance(msg, dict) else getattr(msg, "role", "user")
                content_raw = msg.get("content", "") if isinstance(msg, dict) else getattr(msg, "content", "")
                content = extract_content_and_tool_calls(content_raw).get("text", "")
                created_at = msg.get("created_at") if isinstance(msg, dict) else getattr(msg, "created_at", None)
                if content:
                    message_id = (msg.get("id") if isinstance(msg, dict) else getattr(msg, "id", None))
                    message_id = message_id or (request_message_id(ctx, client_request_id, index)
                                                if client_request_id else None)
                    added = mgr.add_message(session_id, role, content, ctx, created_at=created_at, message_id=message_id)
                    with buf.extraction_lock:
                        buf.ingest_handoff_ids.add(added["message_id"])
                    count += 1
            return {"ingested": True, "count": count}
    @_guard_session_mutation(policy=_SessionGuardPolicy(skip_when=lambda svc, _: svc._tool_result_governance is None))
    def govern_first_view_tool_result(self, params: dict) -> dict:
        """Delegate trusted first-view governance to the optional coordinator."""
        if self._tool_result_governance is None:
            return {
                "ok": True,
                "externalized": 0,
                "failed": 0,
                "content": deepcopy(params.get("content", [])),
                "reason": "externalization_disabled",
            }
        return self._tool_result_governance.govern_first_view_tool_result(params)

    @_attribute_request_usage
    def ingest_batch(self, params: dict) -> dict:
        """Batch ingest through the standard externalization path."""
        return self.ingest(params)

    @capture_outbox_events
    @_guard_session_mutation
    def compact(self, params: dict) -> dict:
        """Run the complete compaction flow under the shared session operation guard."""
        if params.get("prepared") and not params.get("prepareToken"):
            raise ValueError("prepare token required when prepared=true")
        session_id = params.get("sessionId", "unknown")
        ctx = params.get("_ctx") or self.build_context(params)
        try:
            self._load_extraction_recovery_before_accumulation(session_id, ctx)
        except SessionOperationInProgress:
            raise
        except Exception as exc:
            return {"ok": False, "compacted": False, "status": "needs_confirmation",
                    "retryable": False, "error": "durable extraction state unavailable: " + str(exc)}
        _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_COMPACT)
        buf = self.get_session_manager().begin_managed_operation(session_id, ctx)
        try:
            with request_usage_scope(ctx), billing_scope(ctx, stage="compact"), buf.lifecycle_lock:
                return self._compact_impl(params)
        except UsagePersistenceError as exc:
            return {"compacted": False, **self._lifecycle_usage_failure(exc, params, buf, ctx)}
        except (RecoveryNeedsConfirmationError, WriteOutcomeUnknownError) as exc:
            return {"ok": False, "compacted": False, "status": "needs_confirmation",
                    "retryable": False, "error": str(exc)}
        except RecoveryPersistenceError as exc:
            return {"ok": False, "compacted": False, "status": "failed", "retryable": True, "error": str(exc)}
        finally:
            buf.end_operation()

    def _lifecycle_usage_failure(self, exc, params, buf, ctx):
        request_id = safe_client_request_id(params)
        batch = buf.runtime_extensions.get(EXTENSION_KEY, {}).get("batch", {})
        checkpointed = isinstance(batch, dict) and batch.get("owner") == recovery_owner(ctx)
        lifecycle = batch.get("lifecycle", {}) if checkpointed else {}
        if lifecycle.get("kind") == "compaction":
            journal = LifecycleBatchJournal.resume(self.get_session_manager(), buf, ctx)
            self._update_lifecycle_error(journal, exc, retryable=False)
        logger.exception("Lifecycle model usage persistence failed: session=%s", ctx.session_id)
        return normalize_write_result({
            "ok": False, "status": "failed", "error": str(exc), "retryable": False,
            "request_status": "FAILED", "accepted": checkpointed,
            "source_status": "CHECKPOINTED" if checkpointed else "UNKNOWN",
            "semantic_status": lifecycle.get("semantic_status", "UNKNOWN"), "projection_status": "UNKNOWN",
            "archive_id": batch.get("archive_id") if checkpointed else None,
            **error_fields(exc, request_id),
        }, request_id)

    def _compact_impl(self, params: dict) -> dict:
        """Compact session: commit synchronously, return compressed context."""
        prepare_token = params.get("prepareToken")
        prepared_flag = bool(params.get("prepared"))
        if prepare_token:
            prepared = self._consume_prepared_compaction_state(params, str(prepare_token))
        elif prepared_flag:
            raise ValueError("prepare token required when prepared=true")
        else:
            prepared = self.prepare_compaction(params)
        if prepared.get("ok") is False:
            return {
                "ok": False,
                "compacted": False,
                **prepared,
            }
        session_id = prepared["session_id"]
        ctx = prepared["ctx"]
        token_budget = params.get("tokenBudget", 128_000)
        mgr = prepared["mgr"]

        # Estimate tokensBefore
        session = mgr.get_session(session_id, ctx)
        tokens_before = session.get("pending_tokens", 0)

        # Commit synchronously (wait=true)
        journal = prepared.get("_lifecycle_journal")
        degraded_receipt = {}
        if journal is not None:
            lifecycle = journal.batch["lifecycle"]
            reason = lifecycle.get("source_only_reason")
            scope = source_only_recovery(ctx, journal.batch["archive_id"], reason) if reason else nullcontext()
            with scope:
                commit_result = mgr.commit_snapshot(session_id, journal.snapshot, ctx, wait=True,
                                                     archive_id=journal.batch["archive_id"],
                                                     archive_checkpoint=journal)
            if commit_result.get("archived") and commit_result.get("status") == "completed":
                try:
                    outcome = self._lifecycle_extraction_outcome(lifecycle)
                    receipt = journal.finish(reset_window_state=True, outcome=outcome,
                                             resolve_outcome=self._resolve_write_outcome)
                    if receipt.get("semantic_status") in {"DEGRADED", "PARTIAL"}:
                        receipt = normalize_write_result(receipt)
                        fields = (*PUBLIC_FIELDS, "ok", "status", "recovery_mode",
                                  "source_message_ids", "archived_source_ids")
                        degraded_receipt = {key: receipt[key] for key in fields if key in receipt}
                except Exception as exc:
                    return {"ok": False, "compacted": False, "status": "failed",
                            "retryable": True, "error": str(exc), "commit": commit_result}
        else:
            commit_result = mgr.commit(
                session_id, ctx, wait=True, archive_id=prepared.get("archive_id"))

        if not commit_result.get("archived") or commit_result.get("status") in {"failed", "needs_confirmation"}:
            if commit_result.get("status") in {"failed", "needs_confirmation"}:
                return {
                    "ok": False,
                    "compacted": False,
                    "status": commit_result["status"],
                    "retryable": commit_result["status"] != "needs_confirmation",
                    "error": commit_result.get("error", "archive commit failed"),
                    "commit": commit_result,
                    "result": {
                        "summary": "",
                        "tokensBefore": tokens_before,
                    },
                }
            return {
                "ok": True,
                "compacted": False,
                "reason": commit_result.get("reason", "no_archive"),
                "result": {
                    "summary": "",
                    "tokensBefore": tokens_before,
                },
            }

        # Get compressed context (archive overview as summary)
        context = mgr.get_context(session_id, token_budget, ctx)
        summary = _trim_summary(
            context.get("latest_archive_overview", ""),
            _summary_max_chars(self._cfg, params),
        )
        tokens_after = context.get("estimatedTokens", 0)
        self._apply_compact_short_term_index_mode(params)
        archive_id = commit_result.get("archive_id") or prepared.get("archive_id") or f"{session_id}:{ctx.trace_id}"
        compact_chars = _billing_messages_chars(prepared.get("messages") or [])
        if compact_chars == 0 and tokens_before:
            compact_chars = int(tokens_before) * 4
        _service_billing_record(
            self,
            meter_key=MeterKey.OP_MEMORY_COMPACT,
            stage="compact",
            ctx=ctx,
            input_units=compact_chars,
            unit_name="chars",
            idempotency_key=f"compact:{archive_id}",
        )

        result = {
            "ok": True,
            **degraded_receipt,
            "compacted": True,
            "result": {
                "summary": summary,
                "tokensBefore": tokens_before,
                "tokensAfter": tokens_after,
            },
        }
        first_kept_entry_id = (
            commit_result.get("firstKeptEntryId")
            or commit_result.get("first_kept_entry_id")
        )
        if first_kept_entry_id:
            result["result"]["firstKeptEntryId"] = first_kept_entry_id
        return result

    def _apply_compact_short_term_index_mode(self, params: dict) -> None:
        """Apply Phase 1 short-term index semantics without blocking compact success."""
        mode = _short_term_index_mode(params)
        if mode == "off":
            logger.info("compact short-term index update skipped: mode=off")
            return
        if mode == "async":
            logger.info("compact short-term index update deferred: mode=async")
            return

        try:
            ctx = params.get("_ctx") or self.build_context(params)
            drain_stats = self.drain_outbox_sync(account_id=ctx.account_id)
            logger.info(
                "compact short-term index sync processed=%d succeeded=%d failed=%d",
                drain_stats.get("processed", 0),
                drain_stats.get("succeeded", 0),
                drain_stats.get("failed", 0),
            )
        except Exception as exc:
            logger.warning("compact short-term index sync skipped: %s", exc)

    def _build_compaction_state(self, params: dict) -> dict:
        """Build transport-agnostic compact state without mutating extraction progress."""
        session_id = params.get("sessionId", "unknown")
        ctx = params.get("_ctx") or self.build_context(params)
        governance = self._govern_pending_buffer(session_id, ctx)
        if governance.get("retryable"):
            public_governance = {
                key: governance[key]
                for key in (
                    "governed",
                    "changed",
                    "failed_count",
                    "retryable",
                )
                if key in governance
            }
            return {
                "ok": False,
                "status": "tool_result_governance_pending",
                "retryable": True,
                "session_id": session_id,
                "governance": public_governance,
            }
        mgr = self.get_session_manager()
        buf = mgr.get_or_create(session_id, ctx=ctx)
        kind = lifecycle_kind(buf)
        pending_batch = buf.runtime_extensions.get(EXTENSION_KEY, {}).get("batch", {})
        if (buf.runtime_extensions.get(AGENT_TURN_PENDING) or pending_batch.get("agent_async")
                or self._agent_turn_projection_blocks(buf)):
            self._extraction_retry.wake_pending_agent_turn(ctx)
            return {"ok": False, "status": "processing", "retryable": True,
                    "session_id": session_id, "reason": "agent_extraction_pending"}
        if buf.pending_extraction_ids() and kind != "compaction":
            return {"ok": False, "status": "needs_confirmation", "retryable": False,
                    "session_id": session_id,
                    "error": "resume the pending memory batch before compaction"}
        with buf.extraction_lock:
            if kind == "compaction":
                batch = buf.runtime_extensions[EXTENSION_KEY]["batch"]
                source_snapshot = buf.capture_lifecycle_source(
                    [SessionMessage(**value) for value in batch["snapshot"]])
                extraction_state = {"incremental": source_snapshot,
                                    "messages": deepcopy(batch["messages"]),
                                    "session_time": _parse_session_time(batch.get("session_time")),
                                    "tool_stats_text": batch["tool_stats_text"]}
            else:
                source_snapshot = buf.capture_lifecycle_source()
                extraction_state = self._build_incremental_extraction_state(
                    buf, incremental=source_snapshot[buf.extraction_watermark:])

        result = {
            "session_id": session_id,
            "ctx": ctx,
            "mgr": mgr,
            "buffer": buf,
            "source_snapshot": source_snapshot,
            **extraction_state,
        }

        return result

    def _build_incremental_extraction_state(self, buf, incremental=None) -> dict:
        if incremental is None:
            incremental = buf.messages[buf.extraction_watermark:]
        extraction_messages = [
            {"role": message.role, "content": message.content, "id": message.id}
            for message in incremental
            if message.role != "assistant"
        ]
        from extraction.tool_collector import format_tool_stats_text

        session_time = None
        time_source_messages = [
            message for message in incremental
            if message.role != "assistant"
        ] or incremental or buf.messages
        for message in time_source_messages:
            session_time = _parse_session_time(getattr(message, "created_at", None))
            if session_time is not None:
                break

        # Fallback: if created_at is missing or very recent (<24h, likely auto-generated),
        # try to extract date from message content like '[group chat conversation: ...]'.
        now = _dt.now(session_time.tzinfo) if session_time and session_time.tzinfo else _dt.now()
        if session_time is None or abs((now - session_time).total_seconds()) < 86400:
            for message in time_source_messages:
                content = getattr(message, "content", "")
                extracted = _extract_date_from_content(content)
                if extracted is not None:
                    session_time = extracted
                    break

        return {
            "incremental": incremental,
            "messages": extraction_messages,
            "session_time": session_time,
            "tool_stats_text": format_tool_stats_text(buf.usage_stats),
        }

    def _consume_prepared_compaction_state(self, params: dict, prepare_token: str) -> dict:
        result = self._build_compaction_state(params)
        if result.get("ok") is False:
            return result
        ttl_seconds = _positive_int(getattr(self._cfg, "compact_prepare_token_ttl", 300), 300)
        if lifecycle_kind(result["buffer"]) == "compaction":
            journal = self._compaction_journal(result)
            prepared = journal.prepare_state(ttl_seconds)
            if prepared is None or prepared["prepareToken"] != prepare_token:
                raise ValueError("invalid prepare token")
            self._update_lifecycle_error(journal)
            result.update(prepared)
            result["_lifecycle_journal"] = journal
            return result
        archive_id = result["mgr"].get_compaction_prepare_archive_id(result["session_id"])
        if not result["mgr"].consume_compaction_prepare_token(
            result["session_id"],
            prepare_token,
            ttl_seconds=ttl_seconds,
        ):
            raise ValueError("invalid prepare token")
        result["prepareToken"] = prepare_token
        result["archive_id"] = archive_id or None
        return result

    @staticmethod
    def _write_result_has_failures(write_result: dict | None) -> bool:
        if not isinstance(write_result, dict):
            return True
        if write_result.get("ok") is False or write_result.get("status") == "failed":
            return True
        try:
            return int(write_result.get("writes_failed", 0) or 0) > 0
        except (TypeError, ValueError):
            return True

    @staticmethod
    def _plan_field(plan, name: str, default=None):
        if isinstance(plan, dict):
            return plan.get(name, default)
        return getattr(plan, name, default)

    @classmethod
    def _write_result_updates_profile(cls, write_result: dict | None) -> bool:
        if not isinstance(write_result, dict):
            return False

        for plan in write_result.get("plans") or []:
            if cls._plan_field(plan, "action") == "skip":
                continue
            category = str(cls._plan_field(plan, "category", "") or "").lower()
            if category == "profile":
                return True

            uri = str(
                cls._plan_field(plan, "target_uri", None)
                or cls._plan_field(plan, "uri", "")
                or ""
            ).rstrip("/")
            if uri.endswith("/memories/profile") or "/memories/profile/" in uri:
                return True

        return False

    def _invalidate_identity_cache_if_profile_written(
        self,
        session_id: str,
        write_result: dict | None,
    ) -> None:
        if self._write_result_updates_profile(write_result):
            self.get_session_manager().invalidate_topic_slot(session_id, "identity")

    @capture_outbox_events
    @_guard_session_mutation
    def prepare_compaction(self, params: dict) -> dict:
        """Prepare extraction while preventing lifecycle cleanup from interleaving."""
        session_id = params.get("sessionId", "unknown")
        ctx = params.get("_ctx") or self.build_context(params)
        try:
            self._load_extraction_recovery_before_accumulation(session_id, ctx)
        except SessionOperationInProgress:
            raise
        except Exception as exc:
            return {"ok": False, "status": "needs_confirmation", "retryable": False,
                    "error": "durable extraction state unavailable: " + str(exc)}
        _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_COMPACT)
        buf = self.get_session_manager().begin_managed_operation(session_id, ctx)
        try:
            with request_usage_scope(ctx), billing_scope(ctx, stage="prepare_compaction"), buf.lifecycle_lock:
                with buf.lifecycle_source_scope() as conflict:
                    if conflict is not None:
                        return {"ok": False, "status": "processing", "retryable": True,
                                "session_id": session_id, "reason": conflict}
                    buf.begin_extraction()
                    try:
                        return self._prepare_compaction_impl(params)
                    finally:
                        buf.end_extraction()
        except UsagePersistenceError as exc:
            return self._lifecycle_usage_failure(exc, params, buf, ctx)
        except (RecoveryNeedsConfirmationError, WriteOutcomeUnknownError) as exc:
            return {"ok": False, "status": "needs_confirmation", "retryable": False, "error": str(exc)}
        except RecoveryPersistenceError as exc:
            return {"ok": False, "status": "failed", "retryable": True, "error": str(exc)}
        finally:
            buf.end_operation()

    def _prepare_compaction_impl(self, params: dict) -> dict:
        """Prepare incremental extraction state before compact commit."""
        result = self._build_compaction_state(params)
        if result.get("ok") is False:
            return result
        result["mgr"].load_session_state(result["session_id"], result["ctx"])
        buf = result["buffer"]
        incremental = result["incremental"]
        ttl_seconds = _positive_int(getattr(self._cfg, "compact_prepare_token_ttl", 300), 300)

        from service.api import MemoryWriteAPI as _CheckpointWriteAPI
        write_api = self.get_write_api() if result["messages"] else self._write_api
        if (lifecycle_kind(buf) == "compaction"
                or isinstance(write_api, _CheckpointWriteAPI) and result["source_snapshot"]):
            journal = self._compaction_journal(result)
            result["archive_id"] = journal.batch["archive_id"]
            result["_lifecycle_journal"] = journal
            prepared = journal.prepare_state(ttl_seconds)
            self._update_lifecycle_error(journal)
            if prepared is not None:
                result.update(prepared)
                return result
            if journal.batch["messages"]:
                write_result = self._chunk_and_extract(
                    messages=journal.batch["messages"], write_api=write_api, ctx=result["ctx"],
                    session_time=result["session_time"], session_summary=journal.batch["session_summary"],
                    tool_stats_text=journal.batch["tool_stats_text"], extraction_run_id="prepare_compaction",
                    session_id=result["session_id"], archive_id=journal.batch["archive_id"],
                    extraction_journal=journal)
                if self._write_result_has_failures(write_result):
                    raise RuntimeError("compaction extraction write failed")
                self._invalidate_identity_cache_if_profile_written(result["session_id"], write_result)
                if write_result.get("candidates_extracted", 0) > 0:
                    buf.extraction_summary = _update_extraction_summary(buf.extraction_summary, write_result)
                result["write_result"] = write_result
                fast_partial = self._is_fast_partial(write_result)
                extraction_result = {
                    key: deepcopy(write_result[key]) for key in
                    ("writes_completed", "candidates_extracted", "recovery_mode", "failed_nodes", "deferred_items")
                    if key in write_result
                }
                if fast_partial and "failed_nodes" in extraction_result:
                    extraction_result["failed_nodes"] = [
                        {"status": "degraded", **item} for item in extraction_result["failed_nodes"]
                    ]
                journal.mutate(lambda batch: batch["lifecycle"].update(
                    semantic_status=("PARTIAL" if fast_partial
                                     else "DEGRADED" if write_result.get("degraded")
                                     else "COMPLETE"),
                    extraction_result=extraction_result))
            result["prepareToken"] = journal.issue_prepare_token()
            source_ids = set(journal.batch["message_ids"])
            buf.extraction_watermark = max((index + 1 for index, message in enumerate(buf.messages)
                                           if message.id in source_ids), default=buf.extraction_watermark)
            return result

        existing_prepare = result["mgr"].get_compaction_prepare_state(
            result["session_id"],
            ttl_seconds=ttl_seconds,
        )
        if existing_prepare is not None:
            result["prepareToken"] = existing_prepare["prepareToken"]
            result["archive_id"] = existing_prepare.get("archive_id") or None
            return result

        from session.session_manager import generate_archive_id
        archive_id = result["mgr"].get_compaction_prepare_archive_id(result["session_id"]) or generate_archive_id()
        result["archive_id"] = archive_id

        if not incremental:
            result["prepareToken"] = result["mgr"].issue_compaction_prepare_token(
                result["session_id"],
                archive_id=archive_id,
            )
            return result

        if not result["messages"]:
            buf.extraction_watermark = len(buf.messages)
            result["prepareToken"] = result["mgr"].issue_compaction_prepare_token(
                result["session_id"],
                archive_id=archive_id,
            )
            return result

        write_api = self.get_write_api()
        if write_api is None:
            raise RuntimeError("write API unavailable for compaction")

        # Apply chunking if enabled
        write_result = self._chunk_and_extract(
            messages=result["messages"],
            write_api=write_api,
            ctx=result["ctx"],
            session_time=result["session_time"],
            session_summary=buf.extraction_summary,
            tool_stats_text=result["tool_stats_text"],
            extraction_run_id="prepare_compaction",
            session_id=result["session_id"],
            archive_id=archive_id,
        )
        if self._write_result_has_failures(write_result):
            raise RuntimeError("compaction extraction write failed")
        self._invalidate_identity_cache_if_profile_written(result["session_id"], write_result)
        buf.extraction_watermark = len(buf.messages)
        if write_result.get("candidates_extracted", 0) > 0:
            buf.extraction_summary = _update_extraction_summary(
                buf.extraction_summary,
                write_result,
            )
        result["prepareToken"] = result["mgr"].issue_compaction_prepare_token(
            result["session_id"],
            archive_id=archive_id,
        )
        result["write_result"] = write_result
        return result

    def _compaction_journal(self, result):
        from session.session_manager import generate_archive_id
        buf = result["buffer"]
        pending = buf.runtime_extensions.get(EXTENSION_KEY, {}).get("batch")
        snapshot = result["source_snapshot"]
        return LifecycleBatchJournal(result["mgr"], buf, result["ctx"], snapshot,
            kind="compaction", archive_id=(pending["archive_id"] if pending
                else buf.compaction_prepare_archive_id or generate_archive_id()),
            messages=result["messages"],
            session_time=result["session_time"], session_summary=buf.extraction_summary,
            tool_stats_text=result["tool_stats_text"],
            extraction_config=self._new_extraction_config(buf))

    def bootstrap(self, params: dict) -> dict:
        ctx = params.get("_ctx") if isinstance(params, dict) else None
        if ctx is None and getattr(self._cfg, "billing_enabled", False):
            ctx = self.build_context(params)
        _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_READ)
        _service_billing_record(
            self,
            meter_key=MeterKey.OP_MEMORY_READ,
            stage="bootstrap",
            ctx=ctx,
            input_units=1,
            unit_name="call",
        )
        return {"bootstrapped": True}

    def prepare_subagent_spawn(self, params: dict) -> dict:
        return {"prepared": True}

    def on_subagent_ended(self, params: dict) -> dict:
        return {"cleaned": True}

    @staticmethod
    def _lifecycle_extraction_outcome(lifecycle):
        if lifecycle.get("source_only_reason"):
            return {"semantic_status": "DEGRADED", "recovery_mode": "source_only",
                    "error_detail": lifecycle["extraction_error_detail"],
                    **deepcopy(lifecycle.get("extraction_result", {}))}
        return {"semantic_status": lifecycle.get("semantic_status", "COMPLETE"),
                **deepcopy(lifecycle.get("extraction_result", {}))}

    @staticmethod
    def _update_lifecycle_error(journal, exc=None, *, retryable=True):
        if exc is None:
            if journal.batch["lifecycle"].get("last_error"):
                journal.mutate(lambda batch: batch["lifecycle"].pop("last_error", None))
            return
        try:
            needs_confirmation = isinstance(exc, (RecoveryNeedsConfirmationError, WriteOutcomeUnknownError))
            detail = error_fields(exc, journal.batch.get("client_request_id", ""))
            if isinstance(exc, QuotaExceededError):
                detail["http_status"] = exc.http_status
                detail["error_detail"].update(code=exc.error_code, component="billing", retry_action="retry_same_request")
            failure = {"status": "needs_confirmation" if needs_confirmation else "failed",
                       "retryable": retryable and not needs_confirmation,
                       "error": str(exc), **detail}
            journal.mutate(lambda batch: batch["lifecycle"].update(last_error=failure))
        except Exception:
            logger.exception("lifecycle failure checkpoint unavailable: session=%s", journal.buffer.session_id[:8])

    def _save_dispose_snapshot(self, mgr, params, buf, snapshot_ids):
        with buf.session_state_save_lock, mgr._lock, buf.extraction_lock:
            snapshot = [message for message in buf.messages if message.id in snapshot_ids]
        if not snapshot:
            return
        ctx = params.get("_ctx") or self.build_context(params)
        _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_WRITE)
        journal = self._dispose_journal(mgr, buf, ctx, snapshot)
        archive_id = journal.batch["archive_id"]
        try:
            self._update_lifecycle_error(journal)
            archived = self.get_write_api().write_raw_chunk(
                messages=[{"role": message.role, "content": message.content, "id": message.id} for message in snapshot],
                ctx=ctx, session_id=archive_id, chunk_index=0,
                session_time=_parse_session_time(journal.batch.get("session_time")),
                candidate_checkpoint=journal.checkpoint("raw:source"))
            if not archived.get("target_uri"):
                raise RecoveryPersistenceError("dispose source archive requires confirmation")
            _service_billing_record(
                self, meter_key=MeterKey.OP_MEMORY_WRITE, stage="dispose", ctx=ctx,
                input_units=_billing_messages_chars(snapshot), unit_name="chars",
                idempotency_key=f"dispose:{archive_id}",
            )
            journal.finish(outcome={"semantic_status": "DEGRADED", "request_status": "DEGRADED",
                "source_status": "RAW_ARCHIVED", "raw_source_uris": [archived["target_uri"]],
                "error_detail": {"code": "SEMANTIC_EXTRACTION_SKIPPED", "component": "extraction",
                    "request_id": "", "retry_action": "manual_review",
                    "cause": {"message": "dispose extraction threshold or extractable source requirement was not met"}}},
                resolve_outcome=self._resolve_write_outcome)
        except Exception as exc:
            self._update_lifecycle_error(journal, exc)
            raise
        if (_HAS_AGFS and not self._cfg.role_control_enabled
                and ctx.account_id != self._default_account_id):
            recovery = AGFSContextFS.active_session_recovery()
            if recovery is not None:
                recovery[0].post_commit_drain = True

    @capture_outbox_events
    def _run_dispose_background(self, mgr, session_id: str, params: dict, ctx, buf, source_snapshot=None, operation=None) -> None:
        try:
            from service.api import MemoryWriteAPI
            fs = self._write_api._fs if isinstance(self._write_api, MemoryWriteAPI) else None
            if (not self._use_sql and not callable(getattr(type(fs), "session_mutation_lock", None))
                    and not callable(getattr(type(fs), "session_recovery_lock", None))):
                with buf.lifecycle_lock:
                    _run_with_usage_scope(ctx, self._run_dispose_background_impl,
                                          mgr, session_id, params, ctx, buf, source_snapshot,
                                          stage="dispose", transport="worker")
                return
            try:
                effective_ctx = ctx or self.build_context(params)
                while True:
                    # The ordinary extraction worker needs its own SQL connection.
                    # Never wait for its event while holding the session advisory lock.
                    with buf.extraction_lock:
                        event = buf.extraction_done_event if buf.extraction_in_progress else None
                    if event is not None and not event.wait(timeout=600):
                        return
                    with self._session_mutation_scope(effective_ctx) as guard:
                        # An ordinary worker may have started before acquisition.
                        # Release ownership and wait outside it before taking source.
                        with buf.extraction_lock:
                            extraction_active = buf.extraction_in_progress
                        if extraction_active:
                            continue
                        with buf.lifecycle_lock:
                            _run_with_usage_scope(effective_ctx, self._run_dispose_background_impl,
                                                  mgr, session_id, params, effective_ctx, buf, source_snapshot,
                                                  stage="dispose", transport="worker")
                        if guard is not None:
                            guard.ensure_owned()
                    if guard is not None and guard.post_commit_drain:
                        self._async_drain(account_id=effective_ctx.account_id)
                    break
            except Exception as exc:
                logger.error("fenced dispose stopped session=%s: %s", session_id[:8], exc)
        finally:
            if operation is not None:
                operation.release()

    def _dispose_journal(self, mgr, buf, ctx, snapshot):
        from session.session_manager import generate_archive_id
        state = self._build_incremental_extraction_state(buf, incremental=snapshot)
        pending = buf.runtime_extensions.get(EXTENSION_KEY, {}).get("batch")
        return LifecycleBatchJournal(mgr, buf, ctx, snapshot, kind="dispose",
            archive_id=pending["archive_id"] if pending else generate_archive_id(), messages=state["messages"],
            session_time=state["session_time"], session_summary=buf.extraction_summary,
            tool_stats_text=state["tool_stats_text"],
            extraction_config=self._new_extraction_config(buf))

    def _prepare_dispose_source(self, mgr, buf, ctx, params):
        from service.api import MemoryWriteAPI as _CheckpointWriteAPI

        with buf.lifecycle_lock:
            if self._tool_result_externalizer is not None:
                ctx = ctx or self.build_context(params)
                governance = self._govern_pending_buffer(buf.session_id, ctx, _operation_held=True)
                if governance.get("retryable"):
                    return {"ok": False, "status": "tool_result_governance_pending",
                            "retryable": True, "governance": governance}
            with buf.extraction_lock:
                if buf.extraction_in_progress:
                    return {"source_snapshot": None}
                pending_ids = buf.pending_extraction_ids()
                snapshot = buf.capture_lifecycle_source(
                    [message for message in buf.messages if message.id in pending_ids]
                    if pending_ids else buf.messages[buf.extraction_watermark:])
                durable_flush = (snapshot and sum(len(message.content) // 4 for message in snapshot) >= 200
                                 and any(message.role != "assistant" for message in snapshot))
            pending = buf.runtime_extensions.get(EXTENSION_KEY, {}).get("batch", {})
            source_only = pending.get("lifecycle", {}).get("source_only_reason")
            if durable_flush and not source_only and getattr(self._cfg, "billing_enabled", False):
                ctx = ctx or self.build_context(params)
                _service_billing_check_quota(self, ctx, MeterKey.OP_MEMORY_WRITE)
            if durable_flush and (isinstance(self._write_api, _CheckpointWriteAPI)
                    or getattr(self.get_write_api, "__func__", None) is MemoryService.get_write_api):
                write_api = self.get_write_api()
                if isinstance(write_api, _CheckpointWriteAPI):
                    ctx = ctx or self.build_context(params)
                    self._load_extraction_recovery_before_accumulation(buf.session_id, ctx)
                    journal = self._dispose_journal(mgr, buf, ctx, snapshot)
                    return {"source_snapshot": snapshot, "request_id": journal.batch["client_request_id"]}
            return {"source_snapshot": snapshot}

    @capture_outbox_events
    def _run_dispose_background_impl(self, mgr, session_id: str, params: dict, ctx, buf, source_snapshot=None) -> None:
        snapshot_ids: set[str] = set()
        extraction_started = False
        succeeded = False
        effective_ctx = ctx
        journal = None
        source_stack = ExitStack()
        try:
            with buf.extraction_lock:
                event = buf.extraction_done_event if buf.extraction_in_progress else None
            if event is not None:
                from fs.sql_adapter.session_mutation import active_session_guard
                if active_session_guard() is not None:
                    logger.warning("dispose source became active; preserving pending session=%s", session_id[:8])
                    return
                event.wait(timeout=600)
                with buf.extraction_lock:
                    if buf.extraction_in_progress:
                        logger.warning(
                            "dispose: extraction still active after timeout; keeping session=%s",
                            session_id[:8],
                        )
                        return

            with buf.extraction_lock:
                if buf.pending_extraction_ids() and lifecycle_kind(buf) != "dispose":
                    return
            conflict = source_stack.enter_context(buf.lifecycle_source_scope())
            if conflict is not None:
                logger.warning("dispose source preparation busy session=%s: %s", session_id[:8], conflict)
                return

            with buf.extraction_lock:
                original_watermark = buf.extraction_watermark
                pending_ids = buf.pending_extraction_ids()
                snapshot = buf.capture_lifecycle_source(
                    [SessionMessage(**value) for value in buf.runtime_extensions[EXTENSION_KEY]["batch"]["snapshot"]]
                    if pending_ids else source_snapshot if source_snapshot is not None
                    else buf.messages[original_watermark:])
                snapshot_ids = {message.id for message in snapshot}
                pending_tokens = sum(len(message.content) // 4 for message in snapshot)
                extraction_messages = [
                    {"role": message.role, "content": message.content}
                    for message in snapshot
                    if message.role != "assistant"
                ]
                if snapshot:
                    buf.extraction_watermark = max(index + 1 for index, message in enumerate(buf.messages)
                                                   if message.id in snapshot_ids)
                if pending_tokens >= 200 and extraction_messages:
                    buf.begin_extraction()
                    extraction_started = True
                    extraction_summary = buf.extraction_summary

            if pending_tokens >= 200 and extraction_messages:
                write_api = self.get_write_api()
                if write_api is None:
                    raise RuntimeError("dispose write API unavailable")
                effective_ctx = ctx or self.build_context(params)
                from service.api import MemoryWriteAPI as _CheckpointWriteAPI
                if isinstance(write_api, _CheckpointWriteAPI):
                    journal = self._dispose_journal(mgr, buf, effective_ctx, snapshot)
                    extraction_messages = journal.batch["messages"]
                if journal is None or not journal.batch["lifecycle"].get("source_only_reason"):
                    _service_billing_check_quota(self, effective_ctx, MeterKey.OP_MEMORY_WRITE)
                if journal is not None:
                    self._update_lifecycle_error(journal)
                tool_stats_text = ""
                try:
                    from extraction.tool_collector import format_tool_stats_text

                    tool_stats_text = format_tool_stats_text(buf.usage_stats)
                except Exception:
                    pass
                run_id = f"dispose-{uuid4().hex[:12]}"
                write_result = self._chunk_and_extract(
                    messages=extraction_messages,
                    write_api=write_api,
                    ctx=effective_ctx,
                    session_time=None,
                    session_summary=extraction_summary,
                    tool_stats_text=tool_stats_text,
                    extraction_run_id=run_id,
                    session_id=session_id,
                    archive_id=journal.batch["archive_id"] if journal is not None else None,
                    extraction_journal=journal,
                )
                if self._write_result_has_failures(write_result):
                    raise RuntimeError("dispose extraction write failed")
                if journal is not None:
                    assistant_source = [{"role": message.role, "content": message.content, "id": message.id}
                                        for message in snapshot if message.role == "assistant"]
                    if assistant_source:
                        write_api.write_raw_chunk(messages=assistant_source, ctx=effective_ctx,
                            session_id=journal.batch["archive_id"], chunk_index=0,
                            session_time=_parse_session_time(journal.batch.get("session_time")),
                            candidate_checkpoint=journal.checkpoint("raw:assistant"))
                self._invalidate_identity_cache_if_profile_written(session_id, write_result)
                self.drain_outbox_sync(account_id=effective_ctx.account_id)
                if journal is not None:
                    billing_source = journal.batch["archive_id"]
                    raw_uris = [operation["plan"]["target_uri"]
                        for slot, record in journal.batch["slots"].items() if slot.startswith("raw:")
                        for operation in record["operations"].values() if operation.get("status") == "complete"]
                    outcome = self._lifecycle_extraction_outcome(journal.batch["lifecycle"])
                    if self._is_fast_partial(write_result):
                        archived_outcome = self._archived_extraction_outcome(
                            write_result, journal.batch["client_request_id"],
                        )
                        outcome.update(archived_outcome)
                        write_result = {**write_result, **archived_outcome}
                    elif "deferred_items" in write_result:
                        outcome["deferred_items"] = deepcopy(write_result["deferred_items"])
                    outcome.update({key: deepcopy(write_result[key]) for key in
                        ("writes_completed", "candidates_extracted", "recovery_mode", "failed_nodes")
                        if key in write_result})
                    _service_billing_record(
                        self, meter_key=MeterKey.OP_MEMORY_WRITE, stage="dispose", ctx=effective_ctx,
                        input_units=_billing_messages_chars(extraction_messages), unit_name="chars",
                        idempotency_key=f"dispose:{billing_source}",
                    )
                    journal.finish(outcome={**outcome, "source_status": "RAW_ARCHIVED", "raw_source_uris": raw_uris},
                                   resolve_outcome=self._resolve_write_outcome)
                else:
                    self._save_dispose_snapshot(mgr, params, buf, snapshot_ids)
                succeeded = True
                logger.info(
                    "dispose background flush done: run=%s session=%s extracted=%d writes=%d",
                    run_id,
                    session_id[:8],
                    write_result.get("candidates_extracted", 0),
                    write_result.get("writes_completed", 0),
                )
            else:
                self._save_dispose_snapshot(mgr, params, buf, snapshot_ids)
                succeeded = True
        except Exception as exc:
            if snapshot_ids:
                buf.rewind_watermark_to_ids(snapshot_ids)
            if journal is not None:
                self._update_lifecycle_error(journal, exc)
            logger.exception("dispose background flush failed: session=%s", session_id[:8])
        finally:
            source_stack.close()
            if extraction_started:
                buf.end_extraction()
            if succeeded:
                removed_session = mgr.remove_session_if_empty(
                    session_id,
                    buf,
                    ctx=effective_ctx,
                )
                if removed_session:
                    self._flush_session_tool_usage_async(session_id, effective_ctx)

    @_attribute_request_usage
    @capture_outbox_events
    @_guard_session_mutation(policy=_SessionGuardPolicy(skip_when=lambda _, p: not p.get("sessionId"), save_state=False))
    def dispose(self, params: dict | None = None) -> dict:
        """Session end: safely dispatch a non-blocking pending-memory flush."""
        params = params or {}
        self.wake_skill_sedimentation()
        session_id = params.get("sessionId") or params.get("session_id") or ""
        if not session_id:
            return {"disposed": True, "flushed": False, "reason": "no_session_id"}

        mgr = self.get_session_manager()
        ctx = params.get("_ctx")
        if ctx is not None and mgr.has_session(session_id) and not mgr.has_session(session_id, ctx=ctx):
            return {"disposed": True, "flushed": False, "reason": "session_not_found"}
        from service.api import MemoryWriteAPI as _CheckpointWriteAPI
        if (isinstance(self._write_api, _CheckpointWriteAPI) or callable(mgr._get_context_fs)
                or not mgr.has_session(session_id)):
            ctx = ctx or self.build_context(params)
            try:
                self._load_extraction_recovery_before_accumulation(session_id, ctx)
            except SessionOperationInProgress:
                raise
            except Exception as exc:
                return {"disposed": False, "flushed": False, "status": "needs_confirmation",
                        "retryable": False, "error": "durable extraction state unavailable: " + str(exc)}
        try:
            buf = mgr.begin_managed_operation(
                session_id,
                ctx,
                create=False,
            )
        except SessionOperationInProgress as exc:
            if exc.retryable:
                raise
            return {
                "disposed": False,
                "flushed": False,
                "status": 409,
                "error_code": "session_operation_in_progress",
                "conflict_type": exc.conflict_type,
                "retryable": exc.retryable,
            }
        if buf is None:
            return {"disposed": True, "flushed": False, "reason": "session_not_found"}
        operation = _DisposeOperationLease(buf)
        source_stack = ExitStack()
        try:
            deferred = self._dispose_agent_turn(mgr, buf, ctx)
            if deferred is not None:
                return deferred
            with buf.extraction_lock:
                if buf.ordinary_turns_in_progress:
                    return {"disposed": False, "flushed": False, "status": "processing",
                            "retryable": True, "reason": "ordinary_turn_in_progress"}
                pending_kind = lifecycle_kind(buf)
                ordinary_worker_active = pending_kind is None and buf.extraction_in_progress
                if buf.pending_extraction_ids() and pending_kind != "dispose" and not ordinary_worker_active:
                    return {"disposed": False, "flushed": False, "status": "needs_confirmation",
                            "retryable": False, "reason": "pending_memory_batch"}
                if buf.dispose_in_progress:
                    return {
                        "disposed": True,
                        "flushed": False,
                        "status": "background_flush_dispatched",
                        "reason": "dispose_in_progress",
                    }
                operation.claim_dispose()
            source_stack.enter_context(buf.lifecycle_lock)
            conflict = source_stack.enter_context(buf.lifecycle_source_scope(allow_active_extraction=True))
            if conflict is not None:
                return {"disposed": False, "flushed": False, "status": "processing",
                        "retryable": True, "reason": conflict}
            return self._dispose_source_impl(mgr, buf, ctx, params, source_stack, operation)
        finally:
            try:
                source_stack.close()
            finally:
                operation.release(local=True)

    def _dispose_source_impl(self, mgr, buf, ctx, params, source_stack, operation):
        session_id = buf.session_id
        try:
            source_state = self._prepare_dispose_source(mgr, buf, ctx, params)
            if source_state.get("ok") is False:
                return {"disposed": False, "flushed": False, **source_state}
            source_snapshot = source_state["source_snapshot"]
        except Exception as exc:
            if isinstance(exc, RecoveryPersistenceError):
                return {"disposed": False, "flushed": False, "status": "failed",
                        "retryable": True, "error": str(exc)}
            if isinstance(exc, RecoveryNeedsConfirmationError):
                return {"disposed": False, "flushed": False, "status": "needs_confirmation",
                        "retryable": False, "error": str(exc)}
            raise

        fast_path_reason = None
        snapshot_ids = set()
        with buf.extraction_lock:
            extraction_active = buf.extraction_in_progress
            reason = "extraction_in_progress" if extraction_active else "background_flush_dispatched"
            pending_tokens = None
            if not extraction_active and source_snapshot is not None:
                unextracted = source_snapshot
                pending_tokens = sum(len(message.content) // 4 for message in unextracted)
                if not unextracted:
                    reason = "no_pending_messages"
                elif pending_tokens < 200:
                    reason = "below_token_threshold"
                elif not any(message.role != "assistant" for message in unextracted):
                    reason = "no_user_messages"

                if reason in {
                    "no_pending_messages",
                    "below_token_threshold",
                    "no_user_messages",
                }:
                    fast_path_reason = reason
                    if unextracted:
                        snapshot_ids = {message.id for message in unextracted}

        if fast_path_reason is not None:
            self._save_dispose_snapshot(mgr, params, buf, snapshot_ids)
            removed_session = mgr.remove_session_if_empty(
                session_id,
                buf,
                ctx=ctx,
            )
            if removed_session:
                self._flush_session_tool_usage_async(session_id, ctx)

            result = {
                "disposed": True,
                "flushed": False,
                "reason": fast_path_reason,
            }
            if pending_tokens is not None:
                result["pending_tokens"] = pending_tokens
            return result

        # The fixed durable batch now owns eligible real-writer source. The
        # worker acquires its own preparation scope, including inline callers.
        source_stack.close()
        try:
            operation.worker_owned = True
            self._launch_migration_background(
                target=self._run_dispose_background,
                args=(mgr, session_id, params, ctx, buf, source_snapshot, operation),
                name=f"dispose-{session_id[:8]}",
            )
        except Exception as exc:
            operation.release()
            logger.error(
                "dispose background thread unavailable: session=%s: %s",
                session_id[:8],
                exc,
                exc_info=True,
            )
            return {"disposed": True, "flushed": False, "reason": "thread_unavailable"}

        result = {
            "disposed": True,
            "flushed": False,
            "status": "dispose_deferred" if extraction_active else "background_flush_dispatched",
            "reason": reason,
        }
        if source_state.get("request_id"):
            result["request_id"] = source_state["request_id"]
        if pending_tokens is not None:
            result["pending_tokens"] = pending_tokens
        return result

    @_attribute_request_usage
    def wait_until_idle(self, params: dict | None = None) -> dict:
        import time

        params = params or {}
        started = time.monotonic()
        result = self._wait_until_session_idle(params)
        if (not result.get("idle") or not self._cfg.scene_enabled or not self._cfg.scene_generation_enabled
                or not self._param_bool(params, "waitScenes", "wait_scenes", default=False)):
            return result
        self._ensure_scene_runtime()
        ctx = params.get("_ctx") or self.build_context(params)
        owners = (ctx.user_space_name(), ctx.agent_space_name())
        for owner in owners:
            self._scene_manager.flush(ctx.account_id, owner)
        deadline = started + self._idle_timeout_seconds(params)
        while True:
            states = {owner: self._scene_manager.jobs.summary(ctx.account_id, owner) for owner in owners}
            busy_owners = {owner for owner, state in states.items()
                           if state["pending_nodes"] or (state.get("active_job") or {}).get("status")
                           in {"PENDING", "RUNNING"}}
            failed = self._scene_manager.halted or any(
                owner not in busy_owners and (state.get("last_job") or {}).get("status") == "FAILED"
                for owner, state in states.items()
            )
            busy = bool(busy_owners)
            if failed or not busy or time.monotonic() >= deadline:
                return {**result, "idle": not failed and not busy,
                        "reason": "scene_failed" if failed else "scene_in_progress_timeout" if busy else result["reason"],
                        "scenes": states}
            time.sleep(min(.05, max(0, deadline - time.monotonic())))

    def _wait_until_session_idle(self, params: dict | None = None) -> dict:
        """Wait for process-local dispose/extraction/indexing to settle."""
        params = params or {}
        session_id = params.get("sessionId") or params.get("session_id") or ""
        if not session_id:
            return {"idle": False, "reason": "no_session_id"}

        mgr = self.get_session_manager()
        ctx = params.get("_ctx") or self.build_context(params)
        drain_outbox = self._param_bool(params, "drainOutbox", "drain_outbox", default=True)
        wait_outbox = self._param_bool(params, "waitOutbox", "wait_outbox", default=not drain_outbox)
        had_local_session = mgr.has_session(session_id, ctx=ctx)
        try:
            # Preserve the public not-found contract for a known foreign local
            # buffer. An absent local buffer still requires the strict read.
            if had_local_session or not mgr.has_session(session_id):
                local_busy = had_local_session and mgr.get_or_create(
                    session_id, ctx=ctx).active_operation_count > 0
                scope = nullcontext() if local_busy else self._session_mutation_scope(ctx, refresh=False)
                with scope as guard:
                    local_active = False
                    if had_local_session:
                        local = mgr.get_or_create(session_id, ctx=ctx)
                        with local.extraction_lock:
                            local_active = bool(local.active_operation_count or local.dispose_in_progress
                                                or local.extraction_in_progress or local.commit_in_progress)
                    if guard is None or not local_active:
                        self._load_extraction_recovery_before_accumulation(
                            session_id, ctx, force_reload=guard is not None)
        except SessionOperationInProgress:
            raise
        except Exception as exc:
            if isinstance(exc, SessionMutationBusyError):
                return {"idle": False, "reason": "session_mutation_in_progress", "retryable": True}
            return {"idle": False, "reason": "recovery_state_unavailable",
                    "status": "needs_confirmation", "retryable": False,
                    "error": "durable extraction state unavailable: " + str(exc)}
        if not had_local_session and mgr.has_session(session_id, ctx=ctx):
            # Strict observation can materialize an empty finished state. Keep
            # idle from resurrecting a disposed buffer, without removing any
            # source or operation that arrived during that read.
            mgr.remove_session_if_empty(session_id, mgr.get_or_create(session_id, ctx=ctx),
                                        ctx=ctx, require_quiescent=True)
        if not mgr.has_session(session_id, ctx=ctx):
            if drain_outbox:
                drain_stats = self.drain_outbox_sync(account_id=ctx.account_id)
                return {
                    "idle": True,
                    "reason": "session_not_found",
                    "extraction_in_progress": False,
                    "drain": drain_stats,
                }
            outbox_wait = (
                self._wait_for_outbox_idle(ctx, self._idle_timeout_seconds(params))
                if wait_outbox
                else {"idle": True, "outbox": {"skipped": True}}
            )
            if not outbox_wait.get("idle", True):
                return {
                    "idle": False,
                    "reason": "outbox_in_progress_timeout",
                    "extraction_in_progress": False,
                    "outbox": outbox_wait.get("outbox", {}),
                }
            return {
                "idle": True,
                "reason": "session_not_found",
                "extraction_in_progress": False,
                "outbox": outbox_wait.get("outbox", {}),
            }

        buf = mgr.get_or_create(session_id, ctx=ctx)
        timeout_seconds = self._idle_timeout_seconds(params)
        import time as _time

        deadline = _time.monotonic() + timeout_seconds
        while True:
            with buf.extraction_lock:
                extraction_in_progress = bool(buf.extraction_in_progress)
                dispose_in_progress = bool(buf.dispose_in_progress)
                extraction_event = buf.extraction_done_event
                active_extractions = getattr(buf, "extraction_active_count", 0)

            if not extraction_in_progress and not dispose_in_progress:
                break

            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                return {
                    "idle": False,
                    "reason": (
                        "dispose_in_progress_timeout"
                        if dispose_in_progress
                        else "extraction_in_progress_timeout"
                    ),
                    "extraction_in_progress": extraction_in_progress,
                    "dispose_in_progress": dispose_in_progress,
                    "active_extractions": active_extractions,
                }

            # Extraction has an event; dispose itself does not, so poll briefly
            # while sharing the same overall timeout budget for both states.
            if (
                extraction_in_progress
                and extraction_event is not None
                and not extraction_event.is_set()
            ):
                extraction_event.wait(timeout=remaining)
            else:
                _time.sleep(min(0.01, remaining))

        with buf.extraction_lock:
            extension = deepcopy(buf.runtime_extensions.get(EXTENSION_KEY))
            agent_turn_pending = bool(buf.runtime_extensions.get(AGENT_TURN_PENDING))
        if extension is not None:
            batch = extension.get("batch") if isinstance(extension, dict) else None
            if (not isinstance(extension, dict) or extension.get("version") != 1
                    or not isinstance(batch, dict) or batch.get("owner") != recovery_owner(ctx)):
                return {"idle": False, "reason": "extraction_recovery_pending",
                        "status": "needs_confirmation", "retryable": False,
                        "error": "pending extraction batch has a different owner or format"}
            lifecycle = batch.get("lifecycle")
            if "lifecycle" in batch and (not isinstance(lifecycle, dict)
                    or lifecycle.get("kind") not in {"compaction", "dispose"}):
                return {"idle": False, "reason": "lifecycle_recovery_pending",
                        "status": "needs_confirmation", "retryable": False,
                        "error": "pending lifecycle checkpoint is invalid"}
            failure = (lifecycle or {}).get("last_error", {})
            task = batch.get("retry_task")
            if task is not None and not lifecycle:
                self._extraction_retry.wake(ctx, task)
                return {"idle": False, "reason": "extraction_retry_task",
                        "status": task["status"], "recovery_task": deepcopy(task),
                        "retryable": has_schedulable_retry_status(task),
                        "extraction_in_progress": False, "dispose_in_progress": False}
            return {"idle": False, "reason": "lifecycle_recovery_pending" if lifecycle
                    else "extraction_recovery_pending",
                    "status": failure.get("status", "pending"),
                    "retryable": failure.get("retryable", True),
                    "extraction_in_progress": False, "dispose_in_progress": False}

        if agent_turn_pending:
            self._extraction_retry.wake_pending_agent_turn(ctx)
            return {"idle": False, "reason": "agent_extraction_pending", "status": "queued",
                    "retryable": True, "extraction_in_progress": False, "dispose_in_progress": False}

        if drain_outbox:
            drain_stats = self.drain_outbox_sync(account_id=ctx.account_id)
            return {
                "idle": True,
                "reason": "idle",
                "extraction_in_progress": False,
                "drain": drain_stats,
            }

        outbox_wait = (
            self._wait_for_outbox_idle(ctx, timeout_seconds)
            if wait_outbox
            else {"idle": True, "outbox": {"skipped": True}}
        )
        if not outbox_wait.get("idle", True):
            return {
                "idle": False,
                "reason": "outbox_in_progress_timeout",
                "extraction_in_progress": False,
                "outbox": outbox_wait.get("outbox", {}),
            }
        return {
            "idle": True,
            "reason": "idle",
            "extraction_in_progress": False,
            "outbox": outbox_wait.get("outbox", {}),
        }

    @staticmethod
    def _param_bool(params: dict, camel_name: str, snake_name: str, *, default: bool) -> bool:
        value = params.get(camel_name, params.get(snake_name, default))
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"1", "true", "yes", "on"}:
                return True
            if normalized in {"0", "false", "no", "off"}:
                return False
        return default

    @staticmethod
    def _idle_timeout_seconds(params: dict) -> float:
        raw_timeout = params.get("timeoutSeconds")
        if raw_timeout is None:
            raw_timeout = params.get("timeout_seconds")
        if raw_timeout is None:
            raw_timeout = 30
        try:
            timeout_seconds = float(raw_timeout)
        except (TypeError, ValueError):
            timeout_seconds = 30.0
        return max(0.0, timeout_seconds)

    def _index_exclusions(self):
        # Feedback tasks never produce index entries, even when workers are enabled.
        excluded = list(NON_INDEX_FEEDBACK_EVENTS)
        if not self._graph_enabled():
            excluded.append("PROJECT_GRAPH")
        return excluded

    def _wait_for_outbox_idle(self, ctx: RequestContext, timeout_seconds: float) -> dict:
        """Wait for active indexing work; paused graph jobs remain in task/status APIs."""
        import time as _time

        deadline = _time.monotonic() + timeout_seconds
        last_counts = self._count_outbox_unfinished(ctx, index_only=True)
        while True:
            # Idle does not mean successfully indexed. In particular, dead-lettered
            # events and an unavailable status store must never certify completion.
            if (last_counts.get("supported") is False or last_counts.get("error")
                    or int(last_counts.get("failed") or 0) > 0):
                return {"idle": False, "outbox": last_counts}
            total = int(last_counts.get("total") or 0)
            if total <= 0:
                return {"idle": True, "outbox": last_counts}
            if _time.monotonic() >= deadline:
                return {"idle": False, "outbox": last_counts}
            _time.sleep(min(1.0, max(0.0, deadline - _time.monotonic())))
            last_counts = self._count_outbox_unfinished(ctx, index_only=True)

    def _count_outbox_unfinished(self, ctx: RequestContext, *, index_only: bool = False) -> dict:
        try:
            fs = self._get_context_fs()
            outbox_store = self._get_outbox_store(fs) if fs is not None else None
            if outbox_store is not None and hasattr(outbox_store, "count_unfinished"):
                if index_only and _HAS_SQL and isinstance(outbox_store, SQLOutboxStore):
                    return outbox_store.count_unfinished(
                        account_id=ctx.account_id, exclude_event_types=self._index_exclusions())
                return outbox_store.count_unfinished(account_id=ctx.account_id)
            return {"pending": 0, "processing": 0, "total": 0, "supported": False}
        except Exception as exc:
            logger.warning("outbox idle status unavailable: %s", exc)
            return {"pending": 0, "processing": 0, "total": 0, "supported": False, "error": str(exc)}

    def _save_session_state_best_effort(
        self,
        mgr: SessionManager,
        session_id: str,
        params: dict,
    ) -> None:
        try:
            ctx = params.get("_ctx") or self.build_context(params)
            saved = mgr.save_session_state(session_id, ctx)
            from fs.sql_adapter.session_mutation import active_session_guard
            if active_session_guard() is not None and not saved:
                raise RecoveryNeedsConfirmationError("dispose checkpoint was not acknowledged")
        except Exception as exc:
            from fs.sql_adapter.session_mutation import active_session_guard
            if active_session_guard() is not None:
                raise
            logger.warning("dispose session state save skipped session=%s: %s", session_id, exc)

    def get_cumulative_token_usage(self, reset: bool = False) -> dict:
        result: dict = {}
        internal_tool_counts = self._internal_tool_usage.count_snapshot()
        llm = self._llm
        if llm and hasattr(llm, "token_tracker"):
            tracker = llm.token_tracker
            snap = tracker.snapshot_and_reset() if reset else tracker.snapshot()
            result["llm"] = {
                "input_tokens": snap.input_tokens,
                "output_tokens": snap.output_tokens,
                "cache_read": snap.cache_read,
                "cache_write": snap.cache_write,
                "total_tokens": snap.input_tokens + snap.output_tokens,
                "calls": snap.llm_calls,
            }
        if self._embedder and hasattr(self._embedder, "token_tracker"):
            tracker = self._embedder.token_tracker
            snap = tracker.snapshot_and_reset() if reset else tracker.snapshot()
            result["embedding"] = {"total_tokens": snap.embed_tokens, "calls": snap.embed_calls}
        if internal_tool_counts["rounds"] or internal_tool_counts["tool_calls"]:
            result["internal_tool_rounds"] = internal_tool_counts
        if reset:
            self._internal_tool_usage.reset()
        if result:
            result["total_tokens"] = (
                result.get("llm", {}).get("total_tokens", 0)
                + result.get("embedding", {}).get("total_tokens", 0)
            )
        return result

    def get_model_usage_metrics(
        self,
        days: int = 14,
        *,
        account_id: str = "",
        owner_spaces: tuple[str, ...] = (),
    ) -> dict:
        store = self._get_model_usage_store()
        if store is not None:
            metrics = store.metrics(days, account_id, owner_spaces)
            if not metrics['models']['llm']:
                metrics['models']['llm'] = self._provider_cfg.openai_llm_model
            if not metrics['models']['embedding']:
                metrics['models']['embedding'] = (
                    self._provider_cfg.st_model
                    if self._provider_cfg.embedding_provider == 'st'
                    else self._provider_cfg.openai_embedding_model
                )
            if not metrics["models"].get("decision"):
                metrics["models"]["decision"] = self._cfg.decision.model if self._cfg.decision else ""
            return metrics
        decision_tracker = getattr(self._decision_client, "token_tracker", None)
        trackers = {
            "decision": decision_tracker,
            "llm": getattr(self._llm, "token_tracker", None) if self._llm else None,
            "embedding": (
                getattr(self._embedder, "token_tracker", None) if self._embedder else None
            ),
        }
        series_by_date: dict[str, dict] = {}
        for source, tracker in trackers.items():
            if tracker is None or not hasattr(tracker, "daily_snapshot"):
                continue
            for row in tracker.daily_snapshot(
                days, account_id=account_id, owner_spaces=owner_spaces
            ):
                item = series_by_date.setdefault(
                    str(row["date"]),
                    {
                        "date": str(row["date"]),
                        "llm_input": 0,
                        "llm_output": 0,
                        "embedding_input": 0,
                        "decision_input": 0,
                        "decision_output": 0,
                        "total": 0,
                    },
                )
                if source == "decision":
                    item["decision_input"] = int(row["input_tokens"])
                    item["decision_output"] = int(row["output_tokens"])
                elif source == "llm":
                    item["llm_input"] = int(row["input_tokens"])
                    item["llm_output"] = int(row["output_tokens"])
                else:
                    item["embedding_input"] = int(row["embed_tokens"])

        series = [series_by_date[key] for key in sorted(series_by_date)]
        for item in series:
            item["total"] = (item["llm_input"] + item["llm_output"] + item["embedding_input"]
                             + item["decision_input"] + item["decision_output"])

        llm_snapshot = (
            trackers["llm"].scoped_snapshot(account_id, owner_spaces)
            if trackers["llm"] and account_id
            else trackers["llm"].snapshot() if trackers["llm"] else None
        )
        embedding_snapshot = (
            trackers["embedding"].scoped_snapshot(account_id, owner_spaces)
            if trackers["embedding"] and account_id
            else trackers["embedding"].snapshot() if trackers["embedding"] else None
        )
        decision_snapshot = (
            decision_tracker.scoped_snapshot(account_id, owner_spaces)
            if decision_tracker and account_id
            else decision_tracker.snapshot() if decision_tracker else None
        )
        decision = {
            "input_tokens": decision_snapshot.input_tokens if decision_snapshot else 0,
            "output_tokens": decision_snapshot.output_tokens if decision_snapshot else 0,
            "total_tokens": (decision_snapshot.input_tokens + decision_snapshot.output_tokens
                             if decision_snapshot else 0),
            "calls": decision_snapshot.llm_calls if decision_snapshot else 0,
            **(decision_tracker.decision_status(account_id, owner_spaces) if decision_tracker else {
                "failed_calls": 0, "missing_usage_calls": 0,
            }),
        }
        llm = {
            "input_tokens": llm_snapshot.input_tokens if llm_snapshot else 0,
            "output_tokens": llm_snapshot.output_tokens if llm_snapshot else 0,
            "cache_read": llm_snapshot.cache_read if llm_snapshot else 0,
            "cache_write": llm_snapshot.cache_write if llm_snapshot else 0,
            "total_tokens": (
                llm_snapshot.input_tokens + llm_snapshot.output_tokens if llm_snapshot else 0
            ),
            "calls": llm_snapshot.llm_calls if llm_snapshot else 0,
        }
        embedding = {
            "total_tokens": embedding_snapshot.embed_tokens if embedding_snapshot else 0,
            "calls": embedding_snapshot.embed_calls if embedding_snapshot else 0,
        }
        today = (
            series[-1]
            if series
            else {
                "date": "",
                "llm_input": 0,
                "llm_output": 0,
                "embedding_input": 0,
                "decision_input": 0,
                "decision_output": 0,
                "total": 0,
            }
        )
        llm_model = getattr(trackers["llm"], "model", None)
        if not llm_model:
            llm_model = (
                "mock"
                if self._provider_cfg.provider == "mock"
                else self._provider_cfg.openai_llm_model
            )
        embedding_provider = self._provider_cfg.embedding_provider or self._provider_cfg.provider
        embedding_model = getattr(trackers["embedding"], "model", None)
        if not embedding_model:
            if embedding_provider == "st":
                embedding_model = self._provider_cfg.st_model
            elif embedding_provider == "mock":
                embedding_model = "mock"
            else:
                embedding_model = self._provider_cfg.openai_embedding_model
        return {
            "enabled": True,
            "scope": {"account_id": account_id, "owner_spaces": list(owner_spaces)},
            "models": {"llm": llm_model, "embedding": embedding_model,
                       "decision": (getattr(decision_tracker, "model", None)
                                    or (self._cfg.decision.model if self._cfg.decision else ""))},
            "today": today,
            "cumulative": {
                "total_tokens": llm["total_tokens"] + embedding["total_tokens"] + decision["total_tokens"],
                "llm": llm,
                "embedding": embedding,
                "decision": decision,
                "missing_usage_calls": decision["missing_usage_calls"],
                "failed_calls": decision["failed_calls"],
            },
            "series": series,
        }

    def record_retrieval_metric(
        self,
        ctx: RequestContext,
        *,
        request_id: str,
        duration_ms: float,
        scores: list[float],
        categories: list[str],
        rerank_used: bool,
        failed: bool = False,
        trace: dict[str, Any] | None = None,
    ) -> None:
        owner_space = ctx.agent_space_name() if ctx.agent_id else ctx.user_space_name()
        key = (ctx.account_id, owner_space)
        with self._retrieval_monitoring_lock:
            metric = self._retrieval_monitoring.setdefault(key, {
                "queries": 0, "failures": 0, "results": 0, "zero_results": 0,
                "score_total": 0.0, "score_count": 0, "score_min": None,
                "score_max": None, "duration_total_ms": 0.0, "duration_max_ms": 0.0,
                "rerank_used": 0, "by_type": {}, "stages": {},
            })
            metric["queries"] += 1
            metric["failures"] += int(failed)
            metric["results"] += len(scores)
            metric["zero_results"] += int(not scores and not failed)
            metric["duration_total_ms"] += max(0.0, duration_ms)
            metric["duration_max_ms"] = max(metric["duration_max_ms"], duration_ms)
            metric["rerank_used"] += int(rerank_used)
            metric["request_id"] = request_id
            metric["updated_at"] = _dt.now(UTC).isoformat()
            if scores:
                metric["score_total"] += sum(scores)
                metric["score_count"] += len(scores)
                metric["score_min"] = min(scores) if metric["score_min"] is None else min(metric["score_min"], *scores)
                metric["score_max"] = max(scores) if metric["score_max"] is None else max(metric["score_max"], *scores)
            for category in categories:
                metric["by_type"][category] = metric["by_type"].get(category, 0) + 1
            for stage in (trace or {}).get("stages", []):
                name = str(stage.get("name") or stage.get("stage") or "unknown")
                elapsed = float(stage.get("duration_ms") or stage.get("elapsed_ms") or 0.0)
                row = metric["stages"].setdefault(name, {"calls": 0, "total_ms": 0.0, "max_ms": 0.0})
                row["calls"] += 1
                row["total_ms"] += elapsed
                row["max_ms"] = max(row["max_ms"], elapsed)

    def get_retrieval_monitoring_metrics(
        self, account_id: str, owner_spaces: tuple[str, ...] = ()
    ) -> dict[str, Any]:
        visible = set(owner_spaces)
        lock = getattr(self, "_retrieval_monitoring_lock", None)
        if lock is None:
            rows = []
        else:
            with lock:
                rows = [deepcopy(value) for (account, owner), value in self._retrieval_monitoring.items()
                        if account == account_id and (not visible or owner in visible)]
        result = {
            "queries": 0, "failures": 0, "results": 0, "zero_results": 0,
            "score_total": 0.0, "score_count": 0, "score_min": None,
            "score_max": None, "duration_total_ms": 0.0, "duration_max_ms": 0.0,
            "rerank_used": 0, "by_type": {}, "stages": {}, "request_id": "",
        }
        for row in rows:
            for key in ("queries", "failures", "results", "zero_results", "score_total",
                        "score_count", "duration_total_ms", "rerank_used"):
                result[key] += row.get(key, 0)
            result["duration_max_ms"] = max(result["duration_max_ms"], row.get("duration_max_ms", 0.0))
            for key in ("score_min", "score_max"):
                value = row.get(key)
                if value is not None:
                    result[key] = value if result[key] is None else (min if key == "score_min" else max)(result[key], value)
            if row.get("updated_at", "") >= result.get("updated_at", ""):
                result["updated_at"] = row.get("updated_at", "")
                result["request_id"] = row.get("request_id", "")
            for name, count in row.get("by_type", {}).items():
                result["by_type"][name] = result["by_type"].get(name, 0) + count
            for name, stage in row.get("stages", {}).items():
                target = result["stages"].setdefault(name, {"calls": 0, "total_ms": 0.0, "max_ms": 0.0})
                target["calls"] += stage["calls"]
                target["total_ms"] += stage["total_ms"]
                target["max_ms"] = max(target["max_ms"], stage["max_ms"])
        return result

    def get_monitoring_overview(self, ctx: RequestContext) -> dict:
        health = self.health()
        outbox = self._count_outbox_unfinished(ctx)
        worker_alive = bool(self._outbox_thread and self._outbox_thread.is_alive())
        storage_backend = str(health.get("storage_backend") or self._cfg.storage_backend)
        storage_healthy = (
            health.get("sql") == "connected"
            if storage_backend == "sql"
            else health.get("agfs") is True and bool(health.get("agfs_url"))
        )
        lexical = health.get("lexical") if isinstance(health.get("lexical"), dict) else {}
        lexical_backfill = (
            health.get("lexical_backfill")
            if isinstance(health.get("lexical_backfill"), dict)
            else {}
        )
        hybrid_enabled = self._cfg.retrieval_hybrid_enabled and not self._agfs_retrieval_enabled
        lexical_configured = getattr(self._cfg, "retrieval_uses_lexical_projection", hybrid_enabled)
        lexical_healthy = not lexical_configured or lexical.get("available") is True
        backfill_busy = any(
            lexical_backfill.get(key)
            for key in (
                "queued",
                "running",
                "at_capacity",
                "cooldown_failures",
                "last_errors",
                "stopping",
            )
        )
        index_status = "error" if not lexical_healthy else "degraded" if backfill_busy else "ok"
        queue_status = (
            "error"
            if outbox.get("error")
            else "degraded"
            if int(outbox.get("total") or 0) > 0 and not worker_alive
            else "ok"
        )
        service_status = str(health.get("status") or "error")
        if service_status not in {"ok", "degraded", "error"}:
            service_status = "error"
        embedding_provider = self._provider_cfg.embedding_provider or self._provider_cfg.provider
        embedding_model = (
            self._provider_cfg.st_model
            if embedding_provider == "st"
            else "mock"
            if embedding_provider == "mock"
            else self._provider_cfg.openai_embedding_model
        )
        owner_spaces = tuple(ctx.visible_owner_spaces)
        try:
            model_usage = self.get_model_usage_metrics(
                days=1, account_id=ctx.account_id, owner_spaces=owner_spaces
            )
        except Exception:
            model_usage = {"cumulative": {"llm": {}, "embedding": {}}}
        llm_usage = model_usage.get("cumulative", {}).get("llm", {})
        embedding_usage = model_usage.get("cumulative", {}).get("embedding", {})
        retrieval = self.get_retrieval_monitoring_metrics(ctx.account_id, owner_spaces)
        vector_count = None
        if not self._agfs_retrieval_enabled:
            try:
                vector_count = self._get_shared_vector_index().count({
                    "account_id": ctx.account_id,
                    **({"owner_space": list(owner_spaces)} if owner_spaces else {}),
                })
            except Exception:
                pass
        try:
            version = _metadata.version("context-engine")
        except _metadata.PackageNotFoundError:
            version = "dev"
        queries = int(retrieval["queries"])
        score_count = int(retrieval["score_count"])
        average_duration = retrieval["duration_total_ms"] / queries if queries else 0.0
        average_score = retrieval["score_total"] / score_count if score_count else 0.0
        zero_rate = retrieval["zero_results"] / queries * 100 if queries else 0.0
        score_range = (
            f"{retrieval['score_min']:.4f} - {retrieval['score_max']:.4f}"
            if retrieval["score_min"] is not None else "暂无结果"
        )
        components = [
            {
                "id": "service",
                "name": "服务",
                "description": "oGMemory HTTP 服务与核心运行状态。",
                "status": service_status,
                "details": {
                    "后端": health.get("backend", "og-memory"),
                    "版本": version,
                    "状态": health.get("status", "unknown"),
                    "错误": health.get("error", ""),
                },
            },
            {
                "id": "storage",
                "name": "存储",
                "description": "ContextFS 持久化与连接状态。",
                "status": "ok" if storage_healthy else "error",
                "details": {
                    "类型": storage_backend,
                    "连接": health.get("sql") or ("connected" if storage_healthy else "unavailable"),
                    "地址": health.get("agfs_url", ""),
                },
            },
            {
                "id": "models",
                "name": "模型",
                "description": "LLM 与 Embedding 模型配置。",
                "status": "ok" if health.get("llm") else "error",
                "details": {
                    "LLM": health.get("llm", "unavailable"),
                    "Embedding": embedding_model or "unavailable",
                    "Embedding Provider": embedding_provider or "unavailable",
                    "统计范围": "当前服务进程",
                },
                "tables": [{
                    "title": "模型用量",
                    "columns": ["类型", "模型", "Provider", "调用次数", "输入 Token", "输出 Token", "总 Token"],
                    "rows": [
                        ["LLM", health.get("llm", "unknown"), getattr(self._provider_cfg, "provider", "unknown"),
                         int(llm_usage.get("calls") or 0), int(llm_usage.get("input_tokens") or 0),
                         int(llm_usage.get("output_tokens") or 0), int(llm_usage.get("total_tokens") or 0)],
                        ["Embedding", embedding_model or "unknown", embedding_provider or "unknown",
                         int(embedding_usage.get("calls") or 0), int(embedding_usage.get("input_tokens") or 0),
                         "—", int(embedding_usage.get("total_tokens") or 0)],
                    ],
                }],
            },
            {
                "id": "index",
                "name": "索引",
                "description": "向量索引与混合检索投影。",
                "status": index_status,
                "details": {
                    "VectorDB": self._cfg.vector_db_type,
                    "混合检索": hybrid_enabled,
                    "BM25": lexical.get("available") if hybrid_enabled else "未启用",
                    "历史回填": "进行中" if backfill_busy else "就绪",
                    "向量数量": vector_count if vector_count is not None else "不可用",
                },
                "tables": [{
                    "title": "索引规模",
                    "columns": ["范围", "向量数量", "VectorDB", "BM25", "历史回填"],
                    "rows": [[ctx.account_id, vector_count if vector_count is not None else "不可用",
                              self._cfg.vector_db_type, lexical.get("available") if hybrid_enabled else "未启用",
                              "进行中" if backfill_busy else "就绪"]],
                }],
            },
            {
                "id": "queue",
                "name": "任务队列",
                "description": "当前账户的记忆索引异步任务。",
                "status": queue_status,
                "details": {
                    "账户": ctx.account_id,
                    "待处理": int(outbox.get("pending") or 0),
                    "处理中": int(outbox.get("processing") or 0),
                    "总计": int(outbox.get("total") or 0),
                    "后台 Worker": "运行中" if worker_alive else "按需启动",
                    "错误": outbox.get("error", ""),
                },
                "tables": [{
                    "title": "实时队列",
                    "columns": ["队列", "待处理", "处理中", "未完成", "Worker", "错误"],
                    "rows": [["Memory Index Outbox", int(outbox.get("pending") or 0),
                              int(outbox.get("processing") or 0), int(outbox.get("total") or 0),
                              "运行中" if worker_alive else "按需启动", outbox.get("error") or "—"]],
                }],
            },
            {
                "id": "retrieval",
                "name": "检索",
                "description": "记忆语义检索与混合召回能力。",
                "status": "error" if not storage_healthy else index_status,
                "details": {
                    "语义检索": True,
                    "混合检索": hybrid_enabled,
                    "代码检索": bool(self._cfg.code_retrieval_enabled),
                    "Embedding": embedding_model or "unavailable",
                },
                "tables": [
                    {
                        "title": "检索质量与性能",
                        "columns": ["指标", "数值"],
                        "rows": [
                            ["查询总数", queries], ["失败查询", retrieval["failures"]],
                            ["返回结果", retrieval["results"]],
                            ["平均结果/查询", f"{retrieval['results'] / queries if queries else 0:.1f}"],
                            ["零结果查询", retrieval["zero_results"]], ["零结果率", f"{zero_rate:.1f}%"],
                            ["平均分数", f"{average_score:.4f}"], ["分数区间", score_range],
                            ["Rerank 使用", retrieval["rerank_used"]],
                            ["平均端到端延迟", f"{average_duration:.1f} ms"],
                            ["最大端到端延迟", f"{retrieval['duration_max_ms']:.1f} ms"],
                            ["最近请求 ID", retrieval["request_id"] or "暂无"],
                        ],
                    },
                    {
                        "title": "结果类型分布", "columns": ["记忆类型", "结果数"],
                        "rows": [[name, count] for name, count in sorted(retrieval["by_type"].items())],
                    },
                    {
                        "title": "检索阶段", "columns": ["阶段", "次数", "平均耗时", "最大耗时"],
                        "rows": [[name, stage["calls"], f"{stage['total_ms'] / stage['calls']:.1f} ms",
                                  f"{stage['max_ms']:.1f} ms"]
                                 for name, stage in sorted(retrieval["stages"].items())],
                    },
                ],
            },
        ]
        severity = {"ok": 0, "degraded": 1, "error": 2}
        overall_status = max(
            (component["status"] for component in components),
            key=severity.__getitem__,
        )
        return {
            "account_id": ctx.account_id,
            "version": version,
            "status": overall_status,
            "healthy": overall_status == "ok",
            "healthy_count": sum(component["status"] == "ok" for component in components),
            "total_count": len(components),
            "updated_at": _dt.now(UTC).isoformat(),
            "errors": [
                {"component": component["id"], "message": component["details"].get("错误")}
                for component in components if component["details"].get("错误")
            ],
            "components": components,
        }

    def _flush_session_tool_usage_async(
        self,
        session_id: str,
        ctx: RequestContext | None = None,
    ) -> None:
        snapshot = self._internal_tool_usage.session_snapshot(session_id)
        if not snapshot:
            self._internal_tool_usage.clear_session(session_id)
            return
        if not snapshot.get("account_id"):
            snapshot["account_id"] = ctx.account_id if ctx is not None else self._default_account_id
        with self._pending_tool_usage_lock:
            self._pending_tool_usage_snapshots[session_id] = snapshot

        def _write_snapshot():
            try:
                self.get_internal_tool_usage_store().write_session(snapshot)
                with self._pending_tool_usage_lock:
                    self._pending_tool_usage_snapshots.pop(session_id, None)
            except Exception as exc:
                logger.warning("tool usage AGFS write failed: session=%s error=%s", session_id[:8], exc)
                with self._pending_tool_usage_lock:
                    self._pending_tool_usage_snapshots[session_id] = snapshot
            finally:
                self._internal_tool_usage.clear_session(session_id)

        self._launch_migration_background(_write_snapshot, name=f"tool-usage-{session_id[:8]}")

    def get_tool_usage_stats(self, params: dict | None = None) -> dict:
        params = params or {}
        session_id = params.get("session_id") or params.get("sessionId")
        user_id = params.get("user_id") or params.get("userId")
        start_time = params.get("start_time") or params.get("startTime")
        end_time = params.get("end_time") or params.get("endTime")
        pipeline_name = params.get("pipeline")
        include_rounds = str(params.get("include_rounds") or params.get("includeRounds") or "").lower() == "true"
        stats = self._internal_tool_usage.get_stats(
            session_id=session_id,
            user_id=user_id,
            start_time=start_time,
            end_time=end_time,
            pipeline_name=pipeline_name,
            include_rounds=include_rounds,
        )
        if session_id and not stats["summary"]["llm_tool_rounds"] and not stats["summary"]["tool_calls"]:
            with self._pending_tool_usage_lock:
                pending = deepcopy(self._pending_tool_usage_snapshots.get(session_id))
            if pending:
                if not include_rounds:
                    pending.pop("rounds", None)
                    pending.pop("rounds_limit", None)
                    pending.pop("rounds_truncated", None)
                return pending
            try:
                account_id = params.get("accountId") or params.get("account_id") or self._default_account_id
                return self.get_internal_tool_usage_store().read_session(
                    account_id,
                    session_id,
                    include_rounds=include_rounds,
                )
            except Exception:
                logger.debug("tool_usage: AGFS session stats unavailable", exc_info=True)
        return stats

    def health(self) -> dict:
        admission = getattr(self, "_admission", None)
        active = admission.store.status() if admission is not None else None
        if active and active['mode'] == 'import':
            return {"backend": "og-memory", "storage_backend": self._cfg.storage_backend,
                    "status": "maintenance", "migration_phase": active['phase']}
        agfs_required = self._cfg.storage_backend == "agfs"
        info: dict = {
            "backend": "og-memory",
            "storage_backend": self._cfg.storage_backend,
            "agfs": agfs_required and _HAS_AGFS,
            "sql": None,
            "status": "ok",
        }
        try:
            if agfs_required:
                self._require_configured_sql_ready()
                if not _HAS_AGFS:
                    raise RuntimeError(
                        "AGFS backend configured but AGFS client is unavailable"
                    )
                client = self._get_agfs_client()
                client.ls("/")
                info["agfs_transport"] = self._cfg.agfs_transport
                info["agfs_url"] = client.api_base if self._cfg.agfs_transport == "native" else self._agfs_base_url
            else:
                pool = self._get_shared_sql_pool()
                conn = pool.get_connection()
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT 1")
                    conn.rollback()
                finally:
                    pool.return_connection(conn)
                info["sql"] = "connected"
                info["sql_dialect"] = self._cfg.sql_dialect
            info["lexical_provider"] = self._cfg.retrieval_lexical_provider
            if self._cfg.retrieval_uses_lexical_projection:
                if self._lexical_index is None:
                    self._get_shared_projection_index()
                lexical_health = self._lexical_index.health()
                info["lexical"] = lexical_health
                if not lexical_health.get("available", False):
                    raise RuntimeError("configured inverted index is unavailable")
                backfill_health = self._get_lexical_backfill().health()
                info["lexical_backfill"] = backfill_health
                if any(backfill_health.get(key) for key in (
                    "queued", "running", "at_capacity", "cooldown_failures", "last_errors", "stopping",
                )):
                    info["status"] = "degraded"
                    info["error"] = "lexical historical projection is not ready"
            if self._agfs_retrieval_enabled:
                info["retrieval_mode"] = "vector_free"
            elif self._cfg.vector_db_type.strip().casefold() == "milvus":
                info["vector_db"] = {"type": "milvus", "available": False}
                # A cached client can outlive a failed server or revoked grant.
                try:
                    self._get_shared_vector_index().probe(self._cfg.account_id)
                except Exception as exc:
                    raise RuntimeError(
                        f"Milvus vector backend unavailable ({type(exc).__name__})"
                    ) from None
                info["vector_db"]["available"] = True
            llm = self.get_llm()
            info["llm"] = getattr(llm, "model", "unknown")
            if self._cfg.skill_sedimentation_enabled:
                worker_status = (
                    self._skill_sedimentation_worker.status()
                    if self._skill_sedimentation_worker is not None
                    else {"running": False, "last_error": "worker not initialized"}
                )
                worker_status["thread_alive"] = bool(
                    self._skill_sedimentation_thread
                    and self._skill_sedimentation_thread.is_alive()
                )
                trace_store = self._get_trace_event_store()
                worker_status["scheduler_backlog"] = (
                    trace_store.count_skill_work_accounts(**self._skill_account_scope()) if trace_store else None
                )
                info["skill_sedimentation"] = worker_status
                if not worker_status["thread_alive"]:
                    info["status"] = "error"
                    info["error"] = "skill sedimentation worker is not running"
                elif worker_status.get("last_error"):
                    info["status"] = "error"
                    info["error"] = str(worker_status["last_error"])
        except Exception as exc:
            info["status"] = "error"
            info["error"] = str(exc)
        return info
