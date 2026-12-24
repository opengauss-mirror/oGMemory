"""Business operations for searching memory across authorized owners."""

import logging
from collections.abc import Callable
from dataclasses import replace
from time import perf_counter
from typing import NamedTuple

from billing.context import billing_scope, current_billing_context
from billing.models import MeterKey
from core.errors import OperationDeadlineExceededError
from core.models import RequestContext, RetrievedBlock, Role, SearchMemoryResult
from core.operation_deadline import check_deadline, operation_deadline
from providers.token_tracker import request_usage_scope
from retrieval.result_ranker import is_temporal_query, merge_memory_hits

ACCOUNT_SEARCH_TIMEOUT_SECONDS = 10.0
logger = logging.getLogger(__name__)


class PublicHitLocation(NamedTuple):
    uri: str
    memory_type: str
    memory_id: str


class SelectedPublicHit(NamedTuple):
    hit: RetrievedBlock
    location: PublicHitLocation


def check_memory_search_quota(service, ctx: RequestContext) -> None:
    check = getattr(service, "_billing_check_quota", None)
    if callable(check):
        check(ctx, MeterKey.OP_MEMORY_SEARCH)


def record_memory_search(service, ctx: RequestContext, *, request_id: str, top_k: int, hit_count: int) -> None:
    record = getattr(service, "_billing_record", None)
    if callable(record):
        active = current_billing_context()
        with billing_scope(ctx, transport=active.transport if active else "mcp", stage="memory_query"):
            record(
                meter_key=MeterKey.OP_MEMORY_SEARCH,
                stage="memory_query",
                ctx=ctx,
                input_units=1,
                unit_name="query",
                idempotency_key=f"search:{request_id}" if request_id else None,
                metadata={"top_k": top_k, "hits": hit_count},
            )


def search_candidate_limit(read_api, query: str, top_k: int) -> int:
    if not is_temporal_query(query):
        return top_k
    max_top_k = getattr(getattr(read_api, "_cfg", None), "max_top_k", 50)
    return min(max_top_k, 50, max(top_k * 3, 15))


def search_agfs_account(
    service,
    actor: RequestContext,
    account_id: str,
    *,
    query: str,
    top_k: int,
    categories: list[str],
    select_hits: Callable[[list[RetrievedBlock]], list[SelectedPublicHit]],
    memory_directories: list[str] | None = None,
    score_threshold: float | None = None,
    session_id: str | None = None,
) -> tuple[SearchMemoryResult, list[SelectedPublicHit]]:
    """Search each authorized owner once, returning completed work at expiry."""
    role = Role(actor.role)
    if role != Role.ROOT and (role != Role.ADMIN or account_id != actor.account_id):
        raise PermissionError("account access denied")

    billing_ctx = replace(
        actor, account_id=account_id, agent_id="", session_id=session_id or actor.session_id,
        visible_owner_spaces=(),
    )
    check_memory_search_quota(service, billing_ctx)
    result = SearchMemoryResult(query=query)
    owner_hits = []
    started = perf_counter()
    active = current_billing_context()
    transport = active.transport if active else "http"
    try:
        with operation_deadline(ACCOUNT_SEARCH_TIMEOUT_SECONDS):
            admin = service.get_tenant_admin_service()
            users = admin.list_users(actor, account_id).get("users", [])
            check_deadline()
            agents = admin.list_agents(actor, account_id).get("agents", [])
            check_deadline()
            read_api = service.get_read_api()
            search_top_k = search_candidate_limit(read_api, query, top_k)
            for target in _account_owner_contexts(billing_ctx, users, agents):
                check_deadline()
                with request_usage_scope(target), billing_scope(target, transport=transport, stage="memory_query"):
                    scoped = read_api.search_memory(
                        query.strip(),
                        target,
                        top_k=search_top_k,
                        final_top_k=top_k,
                        categories=categories,
                        memory_directories=memory_directories,
                        score_threshold=score_threshold,
                        fill_content_for_top_k=min(top_k, 3),
                        hints={"rank_memory_hits_by_score": True},
                        _include_message_evidence=False,
                    )
                result.partial |= scoped.partial
                owner_kind, _, owner_id = target.visible_owner_spaces[0].partition(":")
                prefix = f"ctx://{account_id}/{owner_kind}s/{owner_id}/"
                owner_hits.extend(hit for hit in scoped.hits if hit.uri.startswith(prefix))
                check_deadline()
    except OperationDeadlineExceededError:
        result.partial = True
    result.hits = merge_memory_hits(owner_hits, top_k)
    selected = select_hits(result.hits)
    recorder = getattr(service, "record_retrieval_metric", None)
    if callable(recorder):
        try:
            recorder(
                billing_ctx, request_id=result.request_id, duration_ms=(perf_counter() - started) * 1000,
                scores=[float(item.hit.score or 0) for item in selected],
                categories=[item.location.memory_type for item in selected],
                rerank_used=bool(getattr(getattr(service, "_cfg", None), "retrieval_global_result_rerank_enabled", False)),
            )
        except Exception:
            logger.debug("account search metric recording failed", exc_info=True)
    record_memory_search(service, billing_ctx, request_id=result.request_id, top_k=top_k, hit_count=len(result.hits))
    return result, selected


def _account_owner_contexts(actor, users, agents):
    user_ids = {str(user["user_id"]) for user in users}
    for user_id in sorted(user_ids):
        yield replace(actor, user_id=user_id, visible_owner_spaces=(f"user:{user_id}",))
    for agent in agents:
        user_id = str(agent.get("owner_user_id") or "")
        if user_id in user_ids:
            agent_id = str(agent["agent_id"])
            yield replace(
                actor, user_id=user_id, agent_id=agent_id, visible_owner_spaces=(f"agent:{agent_id}",)
            )
