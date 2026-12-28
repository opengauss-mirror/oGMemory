"""Public memory-search validation, orchestration and response rendering."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Any, NamedTuple

from billing.context import billing_scope, billing_transport
from core.models import RequestContext, RetrievedBlock, SearchMemoryResult
from providers.token_tracker import request_usage_scope
from retrieval.identity import canonical_uri, memory_unit_key
from server.mcp_resources import (
    MEMORY_TYPES,
    case_owner_fields,
    internal_to_external_uri,
    parse_ogmemory_uri,
    public_type_from_internal,
)
from server.mcp_security import (
    UNTRUSTED_DATA_NOTICE,
    build_mcp_context,
    raise_not_found_or_not_visible,
)
from server.payload_limits import (
    SEARCH_HIT_TEXT_FIELDS,
    apply_feedback_id_budget,
    bounded_grounding,
    configured_max_response_chars,
    mcp_response_chars,
    payload_text_chars,
    validate_request_size,
)
from server.recall_observation import RecallObservation
from service.memory_search import (
    admit_memory_search,
    record_memory_search,
    search_account_memory,
)

logger = logging.getLogger(__name__)


def validate_memory_query(
    service, query, types, top_k, score_threshold, session_id, agent_id, *, extra_fields: Mapping[str, Any] | None = None,
):
    if not (query or "").strip():
        raise ValueError("query must not be empty")
    if top_k < 1 or top_k > 20:
        raise ValueError("top_k must be between 1 and 20")
    requested_types = list(dict.fromkeys(types or MEMORY_TYPES))
    unknown = sorted(t for t in requested_types if t not in MEMORY_TYPES)
    if unknown:
        raise ValueError(f"Unknown memory types: {', '.join(unknown)}")
    validate_request_size(
        service,
        {
            **(extra_fields or {}),
            "query": query,
            "types": requested_types,
            "top_k": top_k,
            "score_threshold": score_threshold,
            "session_id": session_id,
            "agent_id": agent_id,
        },
    )
    return requested_types


def query_memory(
    service: Any,
    *,
    query: str,
    types: list[str] | None = None,
    top_k: int = 5,
    score_threshold: float | None = None,
    use_scene: bool | None = None,
    session_id: str | None = None,
    agent_id: str | None = None,
    transport_headers: dict[str, Any] | None = None,
    allow_stdio_env_auth: bool = True,
    resolved_identity: Any | None = None,
    run_id: str | None = None,
    attempt_id: str | None = None,
    include_feedback_ids: bool = False,
    request_context: Any | None = None,
) -> dict[str, Any]:
    if use_scene is not None and not isinstance(use_scene, bool):
        raise ValueError("use_scene must be boolean")
    feedback_params = dict(run_id=run_id, attempt_id=attempt_id, include_feedback_ids=include_feedback_ids)
    requested_types = validate_memory_query(
        service, query, types, top_k, score_threshold, session_id, agent_id,
        extra_fields={k: v for k, v in feedback_params.items() if v},
    )

    arguments = {"session_id": session_id, "agent_id": agent_id}
    ctx = request_context or build_mcp_context(
        service,
        arguments,
        transport_headers=transport_headers,
        allow_stdio_env_auth=allow_stdio_env_auth,
        resolved_identity=resolved_identity,
    )
    search_top_k = admit_memory_search(service, ctx, query, top_k)
    observation = RecallObservation.start(service, ctx, "mcp_search", query, feedback_params)
    started = time.perf_counter()
    result = _query_memory_hits(
        service, ctx, query, requested_types, top_k=top_k, search_top_k=search_top_k,
        score_threshold=score_threshold, use_scene=use_scene, explicit_types=bool(types),
        include_message_evidence=not types, started=started, observation=observation,
    )
    return _finish_public_search(
        service, ctx, result, requested_types, top_k, query, started=started,
        include_trace=True, include_context_uri=False, include_evidence=True,
        observation=observation, search_top_k=search_top_k,
    )


def query_account_memory(
    service, actor: RequestContext, account_id: str, *, query, types, top_k, score_threshold, session_id,
    empty_scope: bool = False,
):
    """Run AGFS owner traversal or complete a SQL search with an empty authorized scope."""
    requested_types = validate_memory_query(service, query, types, top_k, score_threshold, session_id, None)
    categories, directories = memory_search_filters(service, requested_types, bool(types))
    started = time.perf_counter()
    ctx, result = search_account_memory(
        service, actor, account_id, query=query, top_k=top_k, categories=categories,
        memory_directories=directories, score_threshold=score_threshold, session_id=session_id,
        empty_scope=empty_scope,
        on_failure=lambda ctx: record_failed_search(service, ctx, requested_types, started=started),
    )
    return _finish_public_search(
        service, ctx, result, requested_types, top_k, query, started=started,
        include_trace=empty_scope, include_context_uri=not empty_scope,
    )


def _finish_public_search(
    service, ctx: RequestContext, result: SearchMemoryResult, requested_types: list[str],
    top_k: int, query: str, *, started: float, include_trace: bool, include_context_uri: bool,
    include_evidence: bool = False, observation: RecallObservation | None = None, search_top_k: int | None = None,
):
    public_hits: list[tuple[int, RetrievedBlock]] | None = [] if observation is not None else None
    hits = _select_public_hits(
        result.hits, requested_types, top_k,
        exclusions=observation.search_exclusions if observation is not None else None,
        public_hits=public_hits,
    )
    _record_public_search_metric(service, ctx, result, hits, started=started, include_trace=include_trace)
    if observation is None:
        response = render_memory_search_response(
            service, result, hits, query_fallback=query, include_evidence=include_evidence,
            include_context_uri=include_context_uri,
        )
        record_memory_search(service, ctx, request_id=result.request_id, top_k=top_k, hit_count=len(hits))
        return response
    response_limit = configured_max_response_chars(service)
    payload = _build_public_search_payload(
        service, result, hits, query_fallback=query, include_context_uri=include_context_uri,
    )
    clipped_hits: set[int] = set()
    base_response = _truncate_query_payload(payload, response_limit, clipped=clipped_hits)
    candidate_response, emit_feedback_ids, reserved_overhead, shrunk_clipped = apply_feedback_id_budget(
        payload, base_response, response_limit,
        with_placeholder_ids=observation.with_placeholder_feedback_ids if observation.include_feedback_ids() else None,
        shrink=_shrink_search_for_feedback_ids,
    )
    evidence = getattr(result, "message_evidence", None) if include_evidence else None
    if candidate_response is base_response and reserved_overhead and evidence:
        candidate_response = dict(base_response)
    _attach_message_evidence(candidate_response, evidence, response_limit, reserved_overhead)
    record_memory_search(service, ctx, request_id=result.request_id, top_k=top_k, hit_count=len(hits))
    observation.search(result, "agfs" if _vector_free_memory_query(service) else "vector", search_top_k or top_k)
    if observation.save(
        candidate_response, public_hits=public_hits or (),
        clipped_hits=clipped_hits if shrunk_clipped is None else shrunk_clipped,
        budget=response_limit, emit_ids=emit_feedback_ids,
    ) is not None:
        return candidate_response
    return _attach_message_evidence(base_response, evidence, response_limit) if candidate_response is not base_response else candidate_response


def _attach_message_evidence(
    response: dict[str, Any], evidence: Any, response_limit: int, reserved_overhead: int = 0,
) -> dict[str, Any]:
    if not evidence:
        return response
    from retrieval.evidence.context import evidence_is_incomplete, fit_evidence_payload

    if evidence["evidence"] or evidence_is_incomplete(evidence["diagnostics"]):
        fitted = fit_evidence_payload(evidence, response_limit - mcp_response_chars(response) - reserved_overhead)
        if fitted is not None:
            response["message_evidence"] = fitted
        if fitted is None or len(fitted["evidence"]) < len(evidence["evidence"]):
            response["truncated"] = True
    return response


def _shrink_search_for_feedback_ids(
    payload: dict[str, Any],
    response: dict[str, Any],
    response_limit: int,
    total_chars_for: Callable[[Mapping[str, Any]], int],
) -> tuple[dict[str, Any] | None, set[int]]:
    kept: list[dict[str, Any]] = []
    candidate = {**response, "hits": kept, "truncated": True}
    clipped: set[int] = set()
    for orig_hit in payload["hits"]:
        kept.append(orig_hit)
        if (excess := total_chars_for(candidate) - response_limit) <= 0:
            continue
        hit_text = payload_text_chars(orig_hit, SEARCH_HIT_TEXT_FIELDS)
        if hit_text > excess:
            kept[-1] = _truncate_query_payload({"hits": [orig_hit]}, hit_text - excess)["hits"][0]
            if total_chars_for(candidate) <= response_limit:
                clipped.add(len(kept) - 1)
                break
        kept.pop()
        break
    return (candidate, clipped) if (kept or not response["hits"]) else (None, set())


def _build_public_search_payload(
    service: Any,
    result: SearchMemoryResult,
    hits: list[SelectedPublicHit],
    *,
    query_fallback: str = "",
    include_context_uri: bool = False,
) -> dict[str, Any]:
    return _memory_query_payload(
        service,
        request_id=result.request_id,
        query=result.query or query_fallback,
        hits=[_hit_to_public(item.hit, locator=item.location, include_context_uri=include_context_uri) for item in hits],
        partial=result.partial,
    )


def render_memory_search_response(
    service: Any, result: SearchMemoryResult, hits: list[SelectedPublicHit], *,
    query_fallback: str = "", include_context_uri: bool = False, include_evidence: bool = False,
) -> dict[str, Any]:
    """Render the selected hits once, preserving transport-specific response options."""
    max_chars = configured_max_response_chars(service)
    payload = _build_public_search_payload(
        service, result, hits, query_fallback=query_fallback, include_context_uri=include_context_uri,
    )
    response = _truncate_query_payload(payload, max_chars)
    evidence = getattr(result, "message_evidence", None) if include_evidence else None
    return _attach_message_evidence(response, evidence, max_chars)


def _query_memory_hits(
    service: Any,
    ctx: RequestContext,
    query: str,
    requested_types: list[str],
    *,
    top_k: int,
    search_top_k: int,
    score_threshold: float | None,
    use_scene: bool | None = None,
    explicit_types: bool = False,
    include_message_evidence: bool = False,
    started: float,
    observation: RecallObservation | None = None,
) -> SearchMemoryResult:
    categories, directories = memory_search_filters(service, requested_types, explicit_types)

    try:
        from fs.sql_adapter.pool import psycopg2
        from fs.sql_adapter.session_mutation import active_session_guard
        for attempt in range(2):
            try:
                with request_usage_scope(ctx), billing_scope(ctx, transport=billing_transport(default="mcp"), stage="memory_query"):
                    result = service.get_read_api().search_memory(
                        query.strip(),
                        ctx,
                        top_k=search_top_k,
                        final_top_k=top_k,
                        categories=categories,
                        score_threshold=score_threshold,
                        include_debug=False,
                        fill_content_for_top_k=min(top_k, 3),
                        **({"memory_directories": directories} if directories is not None else {}),
                        **({"use_scene": use_scene} if use_scene is not None else {}),
                        **({"_include_message_evidence": include_message_evidence}
                           if getattr(getattr(service, "_cfg", None), "evidence_enabled", False) is True else {}),
                    )
                break
            except Exception as exc:
                connection_error = psycopg2 is not None and isinstance(
                    exc, (psycopg2.InterfaceError, psycopg2.OperationalError)
                ) and (not getattr(exc, "pgcode", None) or exc.pgcode.startswith("08")
                       or exc.pgcode in {"57P01", "57P02", "57P03"})
                if not connection_error or active_session_guard() is not None:
                    raise
                if attempt:
                    raise RuntimeError(
                        "Memory query failed: database connection unavailable after one retry; "
                        "this does not mean the memory is absent."
                    ) from exc
                logger.warning("MCP memory query lost its database connection; retrying once")

    except Exception as exc:
        record_failed_search(service, ctx, requested_types, started=started)
        if observation is not None:
            observation.failure(exc)
            observation.save(None)
        raise_not_found_or_not_visible(exc)
        raise

    return result


def record_failed_search(service, ctx: RequestContext, requested_types: list[str], *, started: float) -> None:
    recorder = getattr(service, "record_retrieval_metric", None)
    if callable(recorder):
        try:
            recorder(
                ctx,
                request_id="",
                duration_ms=(time.perf_counter() - started) * 1000,
                scores=[],
                categories=requested_types,
                rerank_used=bool(getattr(getattr(service, "_cfg", None), "retrieval_global_result_rerank_enabled", False)),
                failed=True,
            )
        except Exception:
            logger.debug("retrieval monitoring record failed", exc_info=True)


def _record_public_search_metric(
    service: Any, ctx: RequestContext, result: SearchMemoryResult, hits: list[SelectedPublicHit],
    *, started: float, include_trace: bool = False,
) -> None:
    recorder = getattr(service, "record_retrieval_metric", None)
    if callable(recorder):
        try:
            recorder(
                ctx,
                request_id=result.request_id,
                duration_ms=(time.perf_counter() - started) * 1000,
                scores=[float(item.hit.score or 0) for item in hits],
                categories=[item.location.memory_type for item in hits],
                rerank_used=bool(getattr(getattr(service, "_cfg", None), "retrieval_global_result_rerank_enabled", False)),
                **({"trace": result.trace.to_dict() if hasattr(result.trace, "to_dict") else None}
                   if include_trace else {}),
            )
        except Exception:
            logger.debug("retrieval monitoring record failed", exc_info=True)


def memory_search_filters(service, requested_types, explicit_types):
    categories = list(dict.fromkeys(MEMORY_TYPES[t].internal_category for t in requested_types))
    directories = None
    if (_vector_free_memory_query(service) and explicit_types) or any(
        spec.internal_category in categories and name not in requested_types
        for name, spec in MEMORY_TYPES.items()
    ):
        directories = sorted({MEMORY_TYPES[t].directory for t in requested_types})
    return categories, directories


class PublicHitLocation(NamedTuple):
    uri: str
    memory_type: str
    memory_id: str


class SelectedPublicHit(NamedTuple):
    hit: RetrievedBlock
    location: PublicHitLocation


def _public_hit_locator(hit: RetrievedBlock) -> PublicHitLocation:
    external_uri = internal_to_external_uri(hit.uri, category=hit.category)
    parsed = parse_ogmemory_uri(external_uri)
    memory_type = parsed.memory_type or public_type_from_internal(hit.category, hit.uri)
    return PublicHitLocation(external_uri, memory_type, parsed.memory_id or "")


def _select_public_hits(
    hits: Iterable[RetrievedBlock], requested_types: Collection[str], top_k: int,
    *, exclusions: dict[int, str] | None = None, public_hits: list[tuple[int, RetrievedBlock]] | None = None,
) -> list[SelectedPublicHit]:
    selected = []
    hit_list = list(hits) if exclusions is not None else hits
    for index, hit in enumerate(hit_list):
        try:
            location = _public_hit_locator(hit)
        except ValueError:
            if exclusions is not None:
                exclusions[index] = "mapping_failed"
            continue
        if location.memory_type not in requested_types:
            if exclusions is not None:
                exclusions[index] = "type_filter"
            continue
        selected.append(SelectedPublicHit(hit, location))
        if public_hits is not None:
            public_hits.append((index, hit))
        if len(selected) == top_k:
            if exclusions is not None:
                exclusions.update(dict.fromkeys(range(index + 1, len(hit_list)), "top_k"))
            break
    return selected


def _hit_to_public(
    hit: RetrievedBlock, *, include_context_uri: bool = False, locator: PublicHitLocation | None = None
) -> dict[str, Any]:
    external_uri, memory_type, memory_id = locator if locator is not None else _public_hit_locator(hit)
    row = {
        "uri": external_uri,
        "type": memory_type,
        "id": memory_id,
        "score": hit.score,
        "abstract": hit.abstract,
        "has_content": hit.has_content or bool(hit.content_excerpt),
        **case_owner_fields(hit.uri),
    }
    if include_context_uri:
        row["context_uri"] = canonical_uri(hit.uri)
    if hit.overview:
        row["overview"] = hit.overview
    if hit.content_excerpt:
        row["content_excerpt"] = hit.content_excerpt
    if unit_key := memory_unit_key(hit.metadata):
        row["unit_key"] = unit_key
        for field in ("unit_revision", "grounding"):
            if field in hit.metadata:
                row[field] = hit.metadata[field]
    for field in ("when", "who", "where"):
        value = (hit.metadata or {}).get(field)
        if value:
            row[field] = value
    return row


def _vector_free_memory_query(service: Any) -> bool:
    return getattr(getattr(service, "_cfg", None), "retrieval_mode", "default") == "vector_free"


def _memory_query_payload(
    service: Any, *, request_id: str, query: str, hits: list[dict[str, Any]], partial: bool = False,
) -> dict[str, Any]:
    payload = {
        "request_id": request_id,
        "query": query,
        "hits": hits,
        "untrusted_data_notice": UNTRUSTED_DATA_NOTICE,
    }
    vector_free = _vector_free_memory_query(service)
    if vector_free or partial:
        payload["retrieval"] = {
            "mode": "vector_free" if vector_free else "default",
            "status": "partial" if partial else "complete",
        }
    return payload


def _truncate_query_payload(payload: dict[str, Any], max_chars: int, *, clipped: set[int] | None = None) -> dict[str, Any]:
    remaining = max_chars
    truncated = False
    result = dict(payload)
    truncated_hits: list[dict[str, Any]] = []
    for hit in payload.get("hits", []):
        if remaining <= 0:
            truncated = True
            break
        row = dict(hit)
        cut = False
        for field in SEARCH_HIT_TEXT_FIELDS:
            value = row.get(field)
            if not isinstance(value, str):
                continue
            if len(value) > remaining:
                row[field] = value[: max(0, remaining)]
                cut = True
                remaining = 0
            else:
                remaining -= len(value)
        if isinstance(row.get("grounding"), list):
            sources = row["grounding"]
            row["grounding"], used = bounded_grounding(sources, remaining)
            remaining -= used
            cut = cut or len(row["grounding"]) < len(sources)
        if cut:
            truncated = True
            if clipped is not None:
                clipped.add(len(truncated_hits))
        truncated_hits.append(row)
    result["hits"] = truncated_hits
    result["truncated"] = truncated
    return result
