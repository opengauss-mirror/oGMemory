"""Business operations for searching memory across authorized owners."""

from collections.abc import Callable
from dataclasses import dataclass, replace

from billing.context import billing_scope, billing_transport
from billing.models import MeterKey
from core.errors import OperationDeadlineExceededError
from core.models import RequestContext, SearchMemoryResult, agent_space_name, user_space_name
from core.operation_deadline import check_deadline, operation_deadline
from core.validation import validate_search_candidate_limit
from providers.token_tracker import request_usage_scope
from retrieval.result_ranker import is_temporal_query, merge_memory_hits
from service.admin_directory import (
    list_account_agents,
    list_account_users,
    registered_agent_owners,
    registered_user_ids,
    require_admin_account,
)

ACCOUNT_SEARCH_TIMEOUT_SECONDS = 10.0


def check_memory_search_quota(service, ctx: RequestContext) -> None:
    check = getattr(service, "_billing_check_quota", None)
    if callable(check):
        check(ctx, MeterKey.OP_MEMORY_SEARCH)


def record_memory_search(service, ctx: RequestContext, *, request_id: str, top_k: int, hit_count: int) -> None:
    record = getattr(service, "_billing_record", None)
    if callable(record):
        with billing_scope(ctx, transport=billing_transport(default="mcp"), stage="memory_query"):
            record(
                meter_key=MeterKey.OP_MEMORY_SEARCH,
                stage="memory_query",
                ctx=ctx,
                input_units=1,
                unit_name="query",
                idempotency_key=f"search:{request_id}" if request_id else None,
                metadata={"top_k": top_k, "hits": hit_count},
            )


def search_candidate_limit(service, query: str, top_k: int) -> int:
    """Validate the effective candidate count without initializing retrieval."""
    max_top_k = getattr(getattr(service, "_cfg", None), "retrieval_max_top_k", 50)
    candidate_limit = min(max_top_k, 50, max(top_k * 3, 15)) if is_temporal_query(query) else top_k
    validate_search_candidate_limit(candidate_limit, max_top_k)
    return candidate_limit


def _account_search_context(actor: RequestContext, account_id: str, session_id: str | None = None) -> RequestContext:
    """The actor-scoped account context used for billing and retrieval metrics."""
    return replace(actor, account_id=account_id, agent_id="", session_id=session_id or actor.session_id,
                   visible_owner_spaces=())


def admit_memory_search(service, ctx: RequestContext, query: str, top_k: int) -> int:
    limit = search_candidate_limit(service, query, top_k)
    check_memory_search_quota(service, ctx)
    return limit


def search_agfs_account(
    service, actor: RequestContext, account_id: str, *, query: str, top_k: int, categories: list[str],
    memory_directories: list[str] | None = None, score_threshold: float | None = None,
    session_id: str | None = None, on_failure: Callable[[RequestContext], None] | None = None,
) -> SearchMemoryResult:
    """Direct service callers consume and meter domain hits without a public type projection."""
    ctx, result = search_account_memory(
        service, actor, account_id, query=query, top_k=top_k, categories=categories,
        memory_directories=memory_directories, score_threshold=score_threshold,
        session_id=session_id, on_failure=on_failure,
    )
    record_memory_search(service, ctx, request_id=result.request_id, top_k=top_k, hit_count=len(result.hits))
    return result


def search_account_memory(
    service,
    actor: RequestContext,
    account_id: str,
    *,
    query: str,
    top_k: int,
    empty_scope: bool = False,
    categories: list[str],
    memory_directories: list[str] | None = None,
    score_threshold: float | None = None,
    session_id: str | None = None,
    on_failure: Callable[[RequestContext], None] | None = None,
) -> tuple[RequestContext, SearchMemoryResult]:
    """Admit the account search once and return its metering context with the domain result."""
    require_admin_account(actor, account_id)
    ctx = _account_search_context(actor, account_id, session_id)
    limit = admit_memory_search(service, ctx, query, top_k)
    if empty_scope:
        return ctx, SearchMemoryResult(query=query)
    result = _search_agfs_owners(
        service, actor, ctx, query=query, top_k=top_k, search_top_k=limit, categories=categories,
        memory_directories=memory_directories, score_threshold=score_threshold, on_failure=on_failure,
    )
    return ctx, result


def _search_agfs_owners(
    service, actor: RequestContext, billing_ctx: RequestContext, *, query: str, top_k: int,
    search_top_k: int, categories: list[str], memory_directories: list[str] | None,
    score_threshold: float | None, on_failure: Callable[[RequestContext], None] | None,
) -> SearchMemoryResult:
    """Traverse the admitted scope, retaining completed owners at expiry."""
    account_id = billing_ctx.account_id
    result = SearchMemoryResult(query=query)
    owner_hits = []
    transport = billing_transport(default="http")
    targets = ()
    try:
        with operation_deadline(ACCOUNT_SEARCH_TIMEOUT_SECONDS):
            admin = service.get_tenant_admin_service()
            users = list_account_users(admin, actor, account_id)
            check_deadline()
            agents = list_account_agents(admin, actor, account_id)
            check_deadline()
            targets = tuple(_account_owner_contexts(billing_ctx, users, agents))
            if targets:
                read_api = service.get_read_api()
                for target in targets:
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
                            rank_by_score=True,
                            _include_message_evidence=False,
                        )
                    result.partial |= scoped.partial
                    owner_kind, _, owner_id = target.visible_owner_spaces[0].partition(":")
                    prefix = f"ctx://{account_id}/{owner_kind}s/{owner_id}/"
                    owner_hits.extend(hit for hit in scoped.hits if hit.uri.startswith(prefix))
                    check_deadline()
    except OperationDeadlineExceededError:
        result.partial = True
    except Exception:
        if targets and on_failure is not None:
            on_failure(billing_ctx)
        raise
    result.hits = merge_memory_hits(owner_hits, top_k)
    return result


@dataclass(frozen=True)
class AccountOwnerTarget:
    user_id: str
    agent_id: str = ""

    @property
    def owner_space(self) -> str:
        return agent_space_name(self.agent_id) if self.agent_id else user_space_name(self.user_id)


def account_owner_targets(users, agents) -> tuple[AccountOwnerTarget, ...]:
    """Registered users and Agents with a registered owner in this account.

    Administrative owner traversal is distinct from a member's shared-Agent grants.
    """
    user_ids = registered_user_ids(users)
    targets = [AccountOwnerTarget(user_id) for user_id in sorted(user_ids)]
    targets.extend(AccountOwnerTarget(user_id, agent_id)
                   for user_id, agent_id in registered_agent_owners(user_ids, agents))
    return tuple(targets)


def _account_owner_contexts(actor, users, agents):
    for target in account_owner_targets(users, agents):
        yield replace(actor, user_id=target.user_id, agent_id=target.agent_id,
                      visible_owner_spaces=(target.owner_space,))
