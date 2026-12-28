"""Unit tests for the public memory read API."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.errors import ValidationError
from core.models import RequestContext, RetrievalConfig, SearchMemoryResult
from service.api import ReadAPI
from service.memory_search import search_candidate_limit


class _Pipeline:
    def __init__(self, result):
        self.result = result

    def run(self, *_args, **_kwargs):
        return self.result


@pytest.mark.parametrize("include_debug", [False, True])
def test_search_memory_controls_debug_trace(include_debug):
    trace = object()
    result = SimpleNamespace(trace=trace, request_id="request-1")
    api = ReadAPI(pipeline=_Pipeline(result))
    ctx = RequestContext(
        account_id="acct",
        user_id="user",
        agent_id="agent",
        session_id="session",
        trace_id="trace",
    )

    returned = api.search_memory("query", ctx, include_debug=include_debug)

    assert returned.request_id == "request-1"
    assert returned.trace is (trace if include_debug else None)


@pytest.mark.parametrize("query,requested_top_k,effective_top_k", [
    ("support group notes", 9, 9),
    ("support group notes", 10, 10),
    ("support group notes", 11, 11),
    ("When did Caroline join the support group?", 15, 10),
])
def test_search_candidate_limit_matches_precheck_and_read_api(query, requested_top_k, effective_top_k):
    max_top_k = 10
    service = SimpleNamespace(_cfg=SimpleNamespace(retrieval_max_top_k=max_top_k))
    pipeline = Mock()
    pipeline.run.return_value = SearchMemoryResult(query=query)
    api = ReadAPI(pipeline=pipeline, config=RetrievalConfig(max_top_k=max_top_k))
    ctx = RequestContext("acct", "user", "agent", "session", "trace")

    if effective_top_k > max_top_k:
        with pytest.raises(ValidationError) as precheck:
            search_candidate_limit(service, query, requested_top_k)
        with pytest.raises(ValidationError) as read:
            api.search_memory(query, ctx, top_k=effective_top_k)
        assert precheck.value.field == read.value.field == "top_k"
        assert precheck.value.reason == read.value.reason == "top_k=11 exceeds max 10"
        pipeline.run.assert_not_called()
    else:
        assert search_candidate_limit(service, query, requested_top_k) == effective_top_k
        assert api.search_memory(query, ctx, top_k=effective_top_k) is pipeline.run.return_value
        assert pipeline.run.call_args.kwargs["top_k"] == effective_top_k
