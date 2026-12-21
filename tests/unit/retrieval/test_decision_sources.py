from dataclasses import replace
from unittest.mock import Mock

import pytest

from core.errors import OperationDeadlineExceededError
from core.models import RequestContext, RetrievedBlock
from providers.token_tracker import UsagePersistenceError
from retrieval.context_reader import ContextReader
from retrieval.decision_sources import invalid_passage_sources, passage_snapshot
from service.api import ReadAPI

CTX = RequestContext("acct", "user", "agent", "session", "trace")


def tool_unit(key):
    return RetrievedBlock(
        uri="ctx://acct/tools/search", category="tool", content_excerpt="Use pagination.",
        metadata={
            "unit_key": key, "unit_revision": 1, "agent_memory_version": 1,
            "structured_fields": {"tool_name": "search", "units": [{"key": key}]},
        },
    )


def test_recheck_uses_original_requests_and_compares_authorized_targets_and_background():
    target, background = ("ctx://acct/alias", "batch"), ("ctx://acct/alias", "cursor")
    blocks = {target: tool_unit("batch"), background: tool_unit("cursor")}
    blocks[background].metadata["_storage_created_at"] = "2026-01-01T00:00:00Z"
    snapshots = {key: passage_snapshot(block) for key, block in blocks.items()}
    read_many = Mock(return_value=blocks)
    assert not invalid_passage_sources(snapshots, read_many, CTX)
    read_many.assert_called_once_with([target, background], CTX)
    denied = Mock(return_value={target: blocks[target], background: PermissionError()})
    assert invalid_passage_sources(snapshots, denied, CTX) == {background}
    blocks[background].metadata["unit_revision"] = 2
    assert invalid_passage_sources(snapshots, read_many, CTX) == {background}
    blocks[background].metadata.update(unit_revision=1, _storage_created_at="2026-01-02T00:00:00Z")
    assert invalid_passage_sources(snapshots, read_many, CTX) == {background}
    blocks[target] = replace(blocks[target], uri="ctx://acct/another")
    assert invalid_passage_sources(snapshots, read_many, CTX) == {target, background}


def test_revoked_access_invalidates_an_unchanged_body():
    block = RetrievedBlock("ctx://other/note", content_excerpt="body")
    fs = Mock()
    key = block.uri, None
    assert invalid_passage_sources({key: passage_snapshot(block)}, ContextReader(fs).read_many, CTX) == {key}
    fs.read_nodes.assert_not_called()


def test_unavailable_or_changed_sources_cannot_reuse_old_evidence():
    block = RetrievedBlock("ctx://acct/note", content_excerpt="body", metadata={"who": ["Li"]})
    key = (block.uri, None)
    snapshots = {key: passage_snapshot(block)}
    block.metadata["who"].append("Wu")
    original = replace(block, metadata={"who": ["Li"]})
    for result in (
        block, replace(original, content_excerpt="new"), replace(original, abstract="new"),
        replace(original, metadata={"who": ["Li"], "when": "today"}), RetrievedBlock(block.uri),
    ):
        assert invalid_passage_sources(snapshots, Mock(return_value={key: result}), CTX) == {key}


@pytest.mark.parametrize("result", [{}, None, OSError("batch failed")])
def test_missing_or_failed_batch_invalidates_all_inputs(result):
    key = ("ctx://acct/note", None)
    snapshot = passage_snapshot(RetrievedBlock(key[0], content_excerpt="body"))
    assert invalid_passage_sources({key: snapshot}, Mock(side_effect=[result]), CTX) == {key}


@pytest.mark.parametrize("error", [UsagePersistenceError("ledger"), OperationDeadlineExceededError("deadline")])
@pytest.mark.parametrize("per_key", [True, False])
def test_fatal_errors_propagate_from_batch_or_individual_read(error, per_key):
    fs = Mock(dreaming_enabled=False)
    key = "ctx://acct/tools/search", "batch"
    fs.read_nodes.side_effect = [{key[0]: error} if per_key else error]
    api = ReadAPI(None, ContextReader(fs))
    with pytest.raises(type(error)) as caught:
        invalid_passage_sources({key: passage_snapshot(tool_unit("batch"))}, api.read_memories, CTX)
    assert caught.value is error


@pytest.mark.parametrize("fields", [
    None, {"tool_name": "search", "units": []}, {"tool_name": " ", "units": [{"key": "batch"}]},
    {"tool_name": "search", "units": [{"key": "cursor"}]},
])
def test_tool_requires_matching_structure_from_authorized_read(fields):
    block = tool_unit("batch")
    block.metadata["structured_fields"] = fields
    assert passage_snapshot(block) is None


def test_tool_requires_supported_version_and_keeps_original_name():
    block = tool_unit("batch")
    snapshot = passage_snapshot(block)
    block.metadata["structured_fields"]["tool_name"] = "other"
    assert snapshot is not None and passage_snapshot(block) != snapshot
    block.metadata["agent_memory_version"] = 2
    assert passage_snapshot(block) is None


@pytest.mark.parametrize("category, version", [("tool", 1), ("experience", 1), ("tool", True), ("experience", True)])
def test_whole_node_tracks_unit_revisions_without_body_changes(category, version):
    fields = tool_unit("batch").metadata["structured_fields"] if category == "tool" else {"key": "batch"}
    meta = {"agent_memory_version": version, "structured_fields": fields}
    block = RetrievedBlock("ctx://acct/note", category=category, content_excerpt="body", metadata=meta)
    before = passage_snapshot(block)
    meta["agent_memory"] = {"units": {"batch": {"revision": 2}}}
    assert before is not None and passage_snapshot(block) != before
