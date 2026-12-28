from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import retrieval.node_revision as node_revision
from core.errors import OperationDeadlineExceededError
from core.models import RequestContext, RetrievedBlock
from providers.token_tracker import UsagePersistenceError
from retrieval import edge_retrieval_contract, error_policy, evidence_selector
from retrieval.context_reader import ContextReader
from retrieval.decision_documents import build_document
from retrieval.decision_sources import invalid_passage_sources, passage_snapshot
from retrieval.evidence_selector import has_evidence_field_value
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


@pytest.mark.parametrize("field", ["abstract", "overview"])
def test_summary_snapshot_checks_exact_uri_and_overview_without_body(field):
    key, alias = ("ctx://acct/note", None), ("ctx://acct/alias", None)
    block = RetrievedBlock(key[0], **{field: "summary"})
    snapshot = passage_snapshot(block)
    assert snapshot is not None and snapshot.content is None
    assert build_document("N00", snapshot) is None
    assert invalid_passage_sources({key: snapshot, alias: snapshot}, Mock(return_value={key: block, alias: block}), CTX) == set()
    malformed = replace(block, metadata=["malformed"])
    assert passage_snapshot(malformed) is passage_snapshot(replace(block, metadata=[])) is None
    for changed in (replace(block, overview="new"), replace(block, uri=key[0] + "/content.md"), malformed):
        read = Mock(return_value={key: changed, alias: block})
        assert invalid_passage_sources({key: snapshot, alias: snapshot}, read, CTX) == {key}
    assert passage_snapshot(RetrievedBlock(key[0])) is passage_snapshot(replace(block, category="tool")) is None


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


def test_batch_read_mapping_get_oserror_invalidates_all_inputs():
    safe_key, other_key = ("ctx://acct/safe", None), ("ctx://acct/other", None)
    safe, other = RetrievedBlock(safe_key[0], content_excerpt="safe"), RetrievedBlock(other_key[0], content_excerpt="other")
    snapshots = {safe_key: passage_snapshot(safe), other_key: passage_snapshot(other)}
    assert invalid_passage_sources(snapshots, Mock(return_value={safe_key: safe, other_key: other}), CTX) == set()
    get_mock = Mock(side_effect=OSError("map get failed"))
    bad_map = type("BadReadMap", (dict,), {"get": get_mock})()
    read_many = Mock(return_value=bad_map)
    assert invalid_passage_sources(snapshots, read_many, CTX) == {safe_key, other_key}
    read_many.assert_called_once_with([safe_key, other_key], CTX)
    get_mock.assert_called_once()


@pytest.mark.parametrize("error", [UsagePersistenceError("ledger"), OperationDeadlineExceededError("deadline")])
def test_batch_read_mapping_get_fatal_error_propagates(error):
    key = ("ctx://acct/safe", None)
    snapshot = passage_snapshot(RetrievedBlock(key[0], content_excerpt="safe"))
    bad_map = type("BadReadMap", (dict,), {"get": Mock(side_effect=error)})()
    with pytest.raises(type(error)) as caught:
        invalid_passage_sources({key: snapshot}, Mock(return_value=bad_map), CTX)
    assert caught.value is error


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


@pytest.mark.parametrize("field", ["abstract", "overview", "content_excerpt"])
def test_has_evidence_field_value_and_snapshot_guards(field):
    empty, plain = RetrievedBlock("ctx://acct/note", **{field: ""}), SimpleNamespace(**{field: ""})
    assert has_evidence_field_value(empty) and has_evidence_field_value(plain)
    assert not has_evidence_field_value(RetrievedBlock("ctx://acct/note"))
    assert not has_evidence_field_value(SimpleNamespace())
    assert passage_snapshot(empty) is not None
    assert passage_snapshot(plain) is passage_snapshot(replace(empty, metadata=["bad"])) is None


def test_fatal_read_errors_single_source_and_compat_export():
    assert error_policy.FATAL_RETRIEVAL_ERRORS == (OperationDeadlineExceededError, UsagePersistenceError)
    assert set(error_policy.FATAL_RETRIEVAL_ERRORS).issubset(error_policy.FATAL_READ_ERRORS)
    assert evidence_selector.FATAL_READ_ERRORS is error_policy.FATAL_READ_ERRORS


@pytest.mark.parametrize("error", [OperationDeadlineExceededError("deadline"), UsagePersistenceError("ledger")])
def test_graph_snapshot_matches_propagates_fatal_read_errors(error):
    anchor = RetrievedBlock("ctx://acct/anchor", content_excerpt="a", metadata={"version": 1})
    target = RetrievedBlock("ctx://acct/target", content_excerpt="t", metadata={"version": 2})
    meta = {"graph_revision_bindings": {anchor.uri: 1, target.uri: 2}}
    ok_read = Mock(return_value=anchor)
    assert edge_retrieval_contract.graph_snapshot_matches(target, meta, CTX, ok_read) is True
    ok_read.assert_called_once_with(anchor.uri, CTX)
    assert edge_retrieval_contract.graph_snapshot_matches(target, meta, CTX, Mock(side_effect=OSError("io"))) is False
    with pytest.raises(type(error)) as caught:
        edge_retrieval_contract.graph_snapshot_matches(target, meta, CTX, Mock(side_effect=error))
    assert caught.value is error


@pytest.mark.parametrize("base_patch, changed_patch", [
    pytest.param({"metadata": {"version": 1}}, {"metadata": {"version": 2}}, id="version"),
    pytest.param({"metadata": {"canonical_revision": 1}}, {"metadata": {"canonical_revision": 2}}, id="canonical_revision"),
    pytest.param({"metadata": {"status": "active"}}, {"metadata": {"status": "archived"}}, id="status"),
    pytest.param({"metadata": {"lifecycle_status": "active"}}, {"metadata": {"lifecycle_status": "deleted"}}, id="lifecycle_status"),
    pytest.param({"metadata": {"visibility": "visible"}}, {"metadata": {"visibility": "hidden"}}, id="visibility"),
    pytest.param({}, {"abstract": "new abstract"}, id="abstract"),
    pytest.param({}, {"overview": "new overview"}, id="overview"),
    pytest.param({}, {"content_excerpt": "new body"}, id="content_excerpt"),
    pytest.param({"content_excerpt": None}, {"content_excerpt": ""}, id="content_none_vs_empty"),
])
def test_passage_snapshot_detects_revision_lifecycle_and_text_changes(base_patch, changed_patch):
    base = replace(RetrievedBlock("ctx://acct/note", abstract="abs", overview="ov", content_excerpt="body"), **base_patch)
    changed = replace(base, **changed_patch)
    key = (base.uri, None)
    snapshot = passage_snapshot(base)
    assert snapshot is not None and "content_excerpt" not in snapshot.metadata
    assert invalid_passage_sources({key: snapshot}, Mock(return_value={key: base}), CTX) == set()
    assert passage_snapshot(changed) != snapshot
    assert invalid_passage_sources({key: snapshot}, Mock(return_value={key: changed}), CTX) == {key}


@pytest.mark.parametrize("metadata, expected", [
    ({"version": 3, "canonical_revision": 1}, 3), ({"canonical_revision": "2"}, 2), ({"version": True}, None),
    ({"version": 0}, None), ({"version": -1}, None), ({"version": "bad"}, None), ({"version": 1.5}, None), ({}, None), (None, None),
])
def test_canonical_revision_handles_metadata_variants(metadata, expected):
    assert node_revision.canonical_revision(SimpleNamespace(metadata=metadata)) == expected


def test_canonical_revision_single_source_and_compat_export():
    assert edge_retrieval_contract.canonical_revision is node_revision.canonical_revision
    assert node_revision.canonical_revision.__module__ == node_revision.__name__
