# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Connect finalized traces to typed agent memory through the existing outbox."""

import logging
from dataclasses import asdict
from hashlib import sha256

from commit.agent_memory import (
    AgentMemoryArchiveBuilder,
    AgentMemoryConflictError,
    AgentMemoryPolicy,
)
from commit.context_writer import ContextWriter
from commit.identity_resolver import MemoryIdentityResolver
from commit.policy_router import PolicyRouter
from core.models import OutboxEvent, RequestContext
from core.uri_resolver import URIResolver
from extraction.agent_memory import (
    AGENT_CATEGORIES,
    AgentMemoryCandidate,
    AgentMemoryExtractor,
    AgentMemoryPartialError,
    agent_memory_registry,
    agent_memory_quota_error,
)
from fs.trace_contract import iter_skill_trace_pages


logger = logging.getLogger(__name__)


def trace_memory_event(trace_uri: str, ctx: RequestContext) -> OutboxEvent:
    identity = sha256(
        f"agent-memory-v1:{trace_uri}:{ctx.user_id}:{ctx.agent_id}".encode()
    ).hexdigest()[:32]
    return OutboxEvent(
        event_id=identity,
        event_type="EXTRACT_AGENT_MEMORY",
        uri=f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/memories/agent_extraction/{identity}",
        status="PENDING",
        payload={"context": asdict(ctx), "trace_uri": trace_uri},
    )


def process_trace_memory(event, *, trace_store, outbox, fs, llm,
                         directory_summary_enabled=False, vector_index=None, embedder=None,
                         require_model_quota=None, get_feedback_store=None):
    """Persist reviewed proposals before writing their versioned memory units."""
    ctx = RequestContext(**event.payload["context"])
    trace_uri = event.payload["trace_uri"]
    quota_error = None
    if not ctx.agent_id or not trace_uri.startswith(
        f"ctx://{ctx.account_id}/traces/{ctx.session_id}/turns/"
    ):
        raise ValueError("trace memory context does not match its finalized turn")
    if any(
        "items" in candidate.get("structured_fields", {})
        for candidate in event.payload.get("candidates", [])
    ):
        for key in (
            "candidates", "committed_indices", "reextract", "reextract_indices",
            "completed_extraction_tasks", "extraction_failures", "reextract_failures",
            "write_failures", "cursor",
        ):
            event.payload.pop(key, None)
        event.payload.update(committed_count=0, extraction_pending=True)
        outbox.save_payload(event)
    if event.payload.get("reextract"):
        if not event.payload.get("reextract_indices"):
            event.payload["reextract_indices"] = [event.payload.get("committed_count", 0)]
        event.payload.pop("reextract")
        outbox.save_payload(event)
    needs_extract = "candidates" not in event.payload or event.payload.get("extraction_pending")
    if needs_extract or event.payload.get("reextract_indices"):
        if require_model_quota is not None:
            require_model_quota()
        try:
            events, cursor = [], 0
            for page in iter_skill_trace_pages(trace_store, account_id=ctx.account_id, evidence_uri=trace_uri, limit=32):
                events.extend(page["events"])
                cursor = page["next_ordinal"]
            outcomes = None
            if get_feedback_store is not None:
                try:
                    feedback_store = get_feedback_store()
                    outcomes = feedback_store.outcomes(ctx, trace_uri, with_evidence=True) if feedback_store is not None else {}
                except Exception as exc:
                    outcomes = {}
                    logger.warning("Trace outcome lookup failed (%s)", type(exc).__name__)
            extractor = AgentMemoryExtractor(fs, llm, vector_index=vector_index, embedder=embedder, outcomes=outcomes)
        except Exception as exc:
            quota_error = agent_memory_quota_error(exc)
            if quota_error is not None:
                raise quota_error
            error = f"{type(exc).__name__}: {exc}"[:1200]
            event.payload.setdefault("candidates", [])
            if event.payload.get("reextract_indices"):
                event.payload["reextract_failures"] = [
                    {"index": index, "error": error}
                    for index in event.payload["reextract_indices"]
                ]
            if needs_extract:
                event.payload.update(
                    extraction_failures=[{"task": "extraction", "error": error}],
                    extraction_pending=True,
                )
        else:
            if event.payload.get("reextract_indices"):
                indices = list(event.payload["reextract_indices"])
                event.payload["reextract_indices"] = indices
                failures, review_cursor = [], 0
                for index in list(indices):
                    try:
                        candidates = extractor.reextract_candidate(
                            trace_uri, events, ctx, event.payload["candidates"][index]
                        )
                        if len(candidates) > 1:
                            raise ValueError("Agent conflict retry must resolve one candidate")
                    except Exception as exc:
                        quota_error = agent_memory_quota_error(exc)
                        if quota_error is not None:
                            raise quota_error
                        failures.append({"index": index, "error": f"{type(exc).__name__}: {exc}"[:1200]})
                    else:
                        if candidates:
                            event.payload["candidates"][index] = asdict(candidates[0])
                        else:
                            done = event.payload.setdefault("committed_indices", [])
                            if index not in done:
                                done.append(index)
                        indices.remove(index)
                    finally:
                        if not indices:
                            event.payload.pop("reextract_indices", None)
                        event.payload["reextract_failures"] = failures
                        event.payload.setdefault("value_reviews", []).extend(extractor.value_reviews[review_cursor:])
                        review_cursor = len(extractor.value_reviews)
                        outbox.save_payload(event)
            if needs_extract:
                previous_reviews = extractor.value_reviews
                review_cursor = len(previous_reviews)
                try:
                    kwargs = (
                        {"completed_tasks": event.payload["completed_extraction_tasks"]}
                        if "completed_extraction_tasks" in event.payload
                        else {}
                    )
                    candidates = extractor.extract_candidates(trace_uri, events, ctx, **kwargs)
                    failures = []
                except Exception as exc:
                    if isinstance(exc, AgentMemoryPartialError):
                        candidates, failures = exc.candidates, exc.failures
                    else:
                        quota_error = agent_memory_quota_error(exc)
                        candidates = getattr(extractor, "extracted_candidates", [])
                        failures = list(getattr(extractor, "extraction_failures", []))
                        if quota_error is None:
                            failures.append({"task": "extraction", "error": f"{type(exc).__name__}: {exc}"[:1200]})
                event.payload.setdefault("candidates", []).extend(asdict(c) for c in candidates)
                reviews = extractor.value_reviews
                # The extractor resets reviews on entry; an earlier failure must not replay re-extraction reviews.
                if reviews is previous_reviews:
                    reviews = reviews[review_cursor:]
                event.payload.setdefault("value_reviews", []).extend(reviews)
                event.payload.update(
                    completed_extraction_tasks=getattr(
                        extractor, "completed_tasks", event.payload.get("completed_extraction_tasks", [])
                    ),
                    extraction_failures=failures,
                    extraction_pending=bool(failures) or quota_error is not None,
                    cursor=cursor,
                )
        outbox.save_payload(event)
        if quota_error is not None:
            raise quota_error

    registry = agent_memory_registry()
    uris = URIResolver(registry)
    router = PolicyRouter(fs, registry, uris)
    for category in AGENT_CATEGORIES:
        router.register_policy(category, AgentMemoryPolicy(fs, uris))
    writer = ContextWriter(
        fs=fs, llm=llm, policy_router=router,
        archive_builder=AgentMemoryArchiveBuilder(llm, before_summary=require_model_quota), outbox_store=outbox,
        directory_summary_enabled=directory_summary_enabled,
        identity_resolver=MemoryIdentityResolver(fs, uris, registry, router),
        require_index_event=True,
    )
    committed = set(event.payload.get("committed_indices", []))
    committed.update(range(event.payload.get("committed_count", 0)))
    count = event.payload.get("committed_count", 0)
    while count in committed:
        count += 1
    event.payload.update(committed_indices=sorted(committed), committed_count=count)
    outbox.save_payload(event)
    pending = set(event.payload.get("reextract_indices", []))
    write_failures = []
    for index in range(event.payload.get("committed_count", 0), len(event.payload["candidates"])):
        if index in committed or index in pending:
            continue
        proposal = event.payload["candidates"][index]
        if proposal["category"] == "agent_skill":
            continue
        try:
            writer.write_candidate(AgentMemoryCandidate(**proposal), ctx)
        except Exception as exc:
            quota_error = agent_memory_quota_error(exc)
            if quota_error is not None:
                event.payload["write_failures"] = write_failures
                outbox.save_payload(event)
                raise quota_error
            cause = exc
            while cause is not None:
                if isinstance(cause, AgentMemoryConflictError):
                    retries = event.payload.setdefault("reextract_indices", [])
                    if index not in retries:
                        retries.append(index)
                    break
                cause = cause.__cause__
            write_failures.append({"index": index, "error": f"{type(exc).__name__}: {exc}"[:1200]})
        else:
            committed.add(index)
        event.payload["committed_indices"] = sorted(committed)
        count = event.payload.get("committed_count", 0)
        while count in committed:
            count += 1
        event.payload["committed_count"] = count
        event.payload["write_failures"] = write_failures
        outbox.save_payload(event)
    failures = (event.payload.get("extraction_failures", [])
                + event.payload.get("reextract_failures", []) + write_failures)
    if failures:
        raise RuntimeError(
            "Agent memory incomplete: " + "; ".join(item["error"] for item in failures)
        )
