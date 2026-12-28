"""Candidate reads propagate failures while search keeps partial results."""

from unittest.mock import Mock

import pytest

from core.errors import OperationDeadlineExceededError
from core.models import ContextNode, LeafHit, RequestContext, RetrievalConfig, TypedQuery
from providers.token_tracker import UsagePersistenceError
from retrieval.context_reader import ContextReader
from retrieval.evidence_selector import hydrate_evidence
from retrieval.result_ranker import ResultRanker
from service.api import ReadAPI


@pytest.fixture
def reads():
    fs = Mock(dreaming_enabled=False)
    ctx = RequestContext("acct", "user", "agent", "session", "trace")
    return fs, ContextReader(fs), ctx, "ctx://acct/note"


@pytest.mark.parametrize("error", [OperationDeadlineExceededError, UsagePersistenceError])
@pytest.mark.parametrize("hydrate", [False, True])
@pytest.mark.parametrize("path", ["batch", "item", "fallback", "single"])
def test_candidate_read_stops_without_retry(reads, error, path, hydrate):
    fs, reader, ctx, uri = reads
    api = ReadAPI(None, reader)
    failure = error("read stopped")
    if path == "item":
        fs.read_nodes.return_value = {uri: failure}
    else:
        fs.read_nodes.side_effect = failure if path == "batch" else OSError("batch unavailable")
    fs.read_node.side_effect = failure
    with pytest.raises(error) as caught:
        batch = None if path == "single" else api.read_memories
        if hydrate:
            hydrate_evidence([{"uri": uri}], api.read_memory, ctx, read_many=batch)
        elif batch:
            api.read_memories([(uri, None)], ctx)
        else:
            api.read_memory(uri, ctx)
    assert caught.value is failure
    assert fs.read_node.call_count == int(path in ("fallback", "single"))


@pytest.mark.parametrize("error", [OperationDeadlineExceededError, UsagePersistenceError])
def test_search_keeps_other_body_without_rereading_batch(reads, error):
    fs, reader, ctx, uri = reads
    other = ContextNode("ctx://acct/other", "MEMORY", "preference", 1, "user:user", "Title", "", "body")
    fs.read_nodes.return_value = {uri: error("expired"), other.uri: other}
    hits = [LeafHit(uri + "/content.md", 0.9), LeafHit(other.uri + "/content.md", 0.8)]
    blocks = ResultRanker(RetrievalConfig(expand_hierarchy=False)).assemble(
        TypedQuery("query", "MEMORY", [], top_k=2), hits, None, ctx, fill_content_for_top_k=2, context_reader=reader,
    )
    fs.read_nodes.assert_called_once()
    fs.read_node.assert_not_called()
    assert blocks[1].content_excerpt == "body"


def test_ordinary_batch_failure_still_falls_back_and_isolates_missing_node(reads):
    fs, reader, ctx, uri = reads
    fs.read_nodes.side_effect = OSError("batch unavailable")
    fs.read_node.side_effect = FileNotFoundError(uri)
    blocks = ReadAPI(None, reader).read_memories([(uri, None)], ctx)
    fs.read_node.assert_called_once_with(uri, ctx)
    assert isinstance(blocks[uri, None], FileNotFoundError)
