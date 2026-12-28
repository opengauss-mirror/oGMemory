"""Unit tests for IndexRecordBuilder.

Tests verify the critical invariant: all IndexRecords MUST contain
account_id + owner_space in filters to prevent cross-tenant leakage.
"""

from unittest.mock import Mock

import pytest

from core.lexical import lexical_record_from_index_record, lexical_text_digest
from core.models import ContextNode, IndexRecord
from index.index_record_builder import (
    build_agfs_lexical_records,
    build_directory_index_records,
    build_index_records,
    build_single_record,
    _extract_account_id,
    _validate_filters,
    FilterValidationError,
)


@pytest.mark.parametrize("level, field", [
    (0, "abstract_digest"), (1, "overview_digest"), (2, "content_digest"), (3, "content_digest"),
])
def test_lexical_projection_recovers_scoring_digest(level, field):
    record = IndexRecord(
        id="legacy", uri="ctx://acme/users/alice/memories/events/trip", level=level,
        text="Alpine trip", filters={"account_id": "acme", "owner_space": "user:alice"},
    )
    assert lexical_record_from_index_record(record).metadata[field] == lexical_text_digest(record.text)


def test_chroma_preserves_projection_metadata_and_recovers_legacy_digest(tmp_path):
    from providers.vector_index.chroma_index import ChromaVectorIndex

    index = ChromaVectorIndex.__new__(ChromaVectorIndex)
    index._lock_path = str(tmp_path / "chroma.lock")
    index._collection = Mock()
    index._collection.count.return_value = 2
    fields = {"abstract_digest": "a", "overview_digest": "b", "content_digest": "c",
              "node_created_at": "2026-01-01T12:00:00+00:00"}
    record = IndexRecord("new", "ctx://acme/resources/demo", 0, "title",
                         {"account_id": "acme", "owner_space": "agent:main"}, metadata=fields)
    meta = index._record_to_meta(record)
    assert fields.items() <= meta.items()
    index._collection.query.return_value = {
        "ids": [["new", "old"]], "metadatas": [[meta, {"level": 1}]],
        "documents": [["title", "legacy"]], "distances": [[0.1, 0.2]],
    }
    current, legacy = index.search_by_vector([1.0], {}, 2)
    assert fields.items() <= current.metadata.items()
    assert legacy.metadata["overview_digest"] == lexical_text_digest("legacy")


def test_directory_records_emit_matching_field_digests():
    node = ContextNode(
        uri="ctx://acme/users/alice/memories/events", context_type="MEMORY", category="event",
        owner_space="user:alice", level=0, abstract="Alpine trips", overview="Winter hiking", content="",
        metadata={"node_type": "directory", "version": 2},
    )
    abstract, overview = build_directory_index_records(node, "acme")
    for record, field in ((abstract, "abstract_digest"), (overview, "overview_digest")):
        indexed = lexical_record_from_index_record(record)
        assert record.metadata[field] == indexed.metadata[field] == lexical_text_digest(record.text)
        assert "canonical_revision" not in record.metadata
    node.metadata["evidence_source_refs"] = ["source"]
    assert [r.metadata["canonical_revision"] for r in build_directory_index_records(node, "acme")] == [2, 2]


@pytest.mark.parametrize("extra, revision", [({"resource_type": "code_file"}, None), ({}, 7)])
def test_agfs_resource_identity(extra, revision):
    created = "2026-01-01T12:00:00+00:00"
    node = ContextNode("ctx://acme/resources/demo", "RESOURCE", "resource", 2, "agent:main",
                       "title", "summary", "body", metadata={"created_at": created, "version": 7, **extra})
    root, content = build_agfs_lexical_records(node)
    for record in (root, content):
        assert record.metadata.get("canonical_revision") == revision
        assert record.metadata["node_created_at"] == created
    assert root.metadata["abstract_digest"] == lexical_text_digest(node.abstract)
    assert root.metadata["overview_digest"] == lexical_text_digest(node.overview)
    assert content.metadata["content_digest"] == lexical_text_digest(node.content)


class TestExtractAccountId:
    """Tests for _extract_account_id utility."""

    def test_extract_from_user_memory_uri(self):
        uri = "ctx://acme/users/alice/memories/profile"
        account = _extract_account_id(uri)
        assert account == "acme"

    def test_extract_from_agent_memory_uri(self):
        uri = "ctx://acme/agents/bob/memories/cases/case_123"
        account = _extract_account_id(uri)
        assert account == "acme"

    def test_extract_from_skill_uri(self):
        uri = "ctx://acme/agents/bob/skills/generated/code_review"
        account = _extract_account_id(uri)
        assert account == "acme"

    def test_invalid_uri_raises_error(self):
        with pytest.raises(ValueError, match="Invalid URI format"):
            _extract_account_id("not-a-uri")

    def test_missing_account_raises_error(self):
        with pytest.raises(ValueError, match="Invalid URI format"):
            _extract_account_id("ctx:///")


class TestValidateFilters:
    """Tests for _validate_filters utility."""

    def test_all_records_with_valid_filters_pass(self):
        from core.models import IndexRecord

        records = [
            IndexRecord(
                id="abc123",
                uri="ctx://test/users/u1/memories/profile",
                level=0,
                text="abstract",
                filters={"account_id": "test", "owner_space": "user:u1"},
            ),
        ]
        # Should not raise
        _validate_filters(records)

    def test_record_missing_account_id_fails(self):
        from core.models import IndexRecord

        records = [
            IndexRecord(
                id="abc123",
                uri="ctx://test/users/u1/memories/profile",
                level=0,
                text="abstract",
                filters={"owner_space": "user:u1"},  # Missing account_id
            ),
        ]

        with pytest.raises(FilterValidationError) as exc:
            _validate_filters(records)

        assert "account_id" in exc.value.missing_keys

    def test_record_missing_owner_space_fails(self):
        from core.models import IndexRecord

        records = [
            IndexRecord(
                id="abc123",
                uri="ctx://test/users/u1/memories/profile",
                level=0,
                text="abstract",
                filters={"account_id": "test"},  # Missing owner_space
            ),
        ]

        with pytest.raises(FilterValidationError) as exc:
            _validate_filters(records)

        assert "owner_space" in exc.value.missing_keys

    def test_record_missing_both_keys_fails(self):
        from core.models import IndexRecord

        records = [
            IndexRecord(
                id="abc123",
                uri="ctx://test/users/u1/memories/profile",
                level=0,
                text="abstract",
                filters={},  # Missing both
            ),
        ]

        with pytest.raises(FilterValidationError) as exc:
            _validate_filters(records)

        assert exc.value.missing_keys == ("account_id", "owner_space")


class TestBuildIndexRecords:
    """Tests for build_index_records function."""

    def test_memory_leaf_indexes_abstract_and_content(self):
        node = ContextNode(
            uri="ctx://acme/users/alice/memories/profile",
            context_type="MEMORY",
            category="profile",
            level=3,
            owner_space="user:alice",
            abstract="User profile",
            overview="Detailed overview",
            content="Full content",
            metadata={"_storage_created_at": "2026-01-01 20:00:00+08:00"},
        )

        records = build_index_records(node)

        assert [r.level for r in records] == [0, 2]
        assert all(r.metadata["node_created_at"] == "2026-01-01T12:00:00+00:00" for r in records)
        l2 = records[1]
        assert l2.text == "Full content"

    def test_memory_leaf_indexes_abstract_only(self):
        node = ContextNode(
            uri="ctx://acme/users/alice/memories/profile",
            context_type="MEMORY",
            category="profile",
            level=3,
            owner_space="user:alice",
            abstract="User profile",
            overview="Detailed overview",
            content="",  # No content
        )

        records = build_index_records(node)

        assert [r.level for r in records] == [0]
        assert records[0].text == "User profile"

    def test_l2_record_has_correct_uri(self):
        node = ContextNode(
            uri="ctx://acme/users/alice/memories/profile",
            context_type="MEMORY",
            category="profile",
            level=3,
            owner_space="user:alice",
            abstract="User profile",
            overview="Detailed overview",
            content="Full content",
        )

        records = build_index_records(node)

        l2 = [r for r in records if r.level == 2][0]
        assert l2.uri == "ctx://acme/users/alice/memories/profile/content.md"
        assert l2.metadata["parent_uri"] == "ctx://acme/users/alice/memories/profile"

    def test_all_records_contain_account_id_filter(self):
        """CRITICAL: This is the cross-tenant leakage prevention test."""
        node = ContextNode(
            uri="ctx://acme/users/alice/memories/profile",
            context_type="MEMORY",
            category="profile",
            level=3,
            owner_space="user:alice",
            abstract="User profile",
            overview="Detailed overview",
            content="Full content",
        )

        records = build_index_records(node)

        for record in records:
            assert "account_id" in record.filters, (
                f"Record level {record.level} missing account_id in filters. "
                "This causes SILENT cross-tenant leakage!"
            )
            assert record.filters["account_id"] == "acme"

    def test_all_records_contain_owner_space_filter(self):
        """CRITICAL: This is the cross-tenant leakage prevention test."""
        node = ContextNode(
            uri="ctx://acme/users/alice/memories/profile",
            context_type="MEMORY",
            category="profile",
            level=3,
            owner_space="user:alice",
            abstract="User profile",
            overview="Detailed overview",
            content="Full content",
        )

        records = build_index_records(node)

        for record in records:
            assert "owner_space" in record.filters, (
                f"Record level {record.level} missing owner_space in filters. "
                "This causes SILENT cross-tenant leakage!"
            )
            assert record.filters["owner_space"] == "user:alice"

    def test_all_records_contain_category_and_context_type(self):
        node = ContextNode(
            uri="ctx://acme/users/alice/memories/profile",
            context_type="MEMORY",
            category="profile",
            level=3,
            owner_space="user:alice",
            abstract="User profile",
            overview="Detailed overview",
            content="Full content",
        )

        records = build_index_records(node)

        for record in records:
            assert record.filters["category"] == "profile"
            assert record.filters["context_type"] == "MEMORY"

    def test_l2_record_parent_uri_points_to_node(self):
        node = ContextNode(
            uri="ctx://acme/users/alice/memories/preferences/coding_style",
            context_type="MEMORY",
            category="preference",
            level=3,
            owner_space="user_space_alice",
            abstract="Coding style preference",
            overview="Detailed overview",
            content="Full content",
        )

        records = build_index_records(node)

        l2 = [r for r in records if r.level == 2][0]
        assert l2.metadata["parent_uri"] == "ctx://acme/users/alice/memories/preferences/coding_style"

    def test_id_is_stable(self):
        """Same URI and level should produce same ID."""
        node = ContextNode(
            uri="ctx://acme/users/alice/memories/profile",
            context_type="MEMORY",
            category="profile",
            level=3,
            owner_space="user:alice",
            abstract="User profile",
            overview="Detailed overview",
            content="Full content",
        )

        records1 = build_index_records(node)
        records2 = build_index_records(node)

        for r1, r2 in zip(records1, records2):
            assert r1.id == r2.id

    def test_agent_uri_extract_account_correctly(self):
        node = ContextNode(
            uri="ctx://bigco/agents/agent-007/memories/cases/case_123",
            context_type="MEMORY",
            category="case",
            level=5,
            owner_space="agent:agent-007",
            abstract="Agent case",
            overview="Case overview",
            content="Case content",
        )

        records = build_index_records(node)

        for record in records:
            assert record.filters["account_id"] == "bigco"


class TestBuildSingleRecord:
    """Tests for build_single_record utility function."""

    def test_builds_valid_record(self):
        record = build_single_record(
            uri="ctx://test/users/u1/memories/profile",
            level=0,
            text="abstract",
            account_id="test",
            owner_space="user:u1",
            category="profile",
            context_type="MEMORY",
        )

        assert record.uri == "ctx://test/users/u1/memories/profile"
        assert record.level == 0
        assert record.text == "abstract"

    def test_record_has_mandatory_filters(self):
        record = build_single_record(
            uri="ctx://test/users/u1/memories/profile",
            level=0,
            text="abstract",
            account_id="test",
            owner_space="user:u1",
            category="profile",
            context_type="MEMORY",
        )

        assert record.filters["account_id"] == "test"
        assert record.filters["owner_space"] == "user:u1"

    def test_record_has_category_and_context_type_in_filters(self):
        record = build_single_record(
            uri="ctx://test/users/u1/memories/preferences/coding_style",
            level=0,
            text="abstract",
            account_id="test",
            owner_space="user:u1",
            category="preference",
            context_type="MEMORY",
        )

        assert record.filters["category"] == "preference"
        assert record.filters["context_type"] == "MEMORY"

    def test_empty_account_id_raises_error(self):
        with pytest.raises(FilterValidationError) as exc:
            build_single_record(
                uri="ctx://test/users/u1/memories/profile",
                level=0,
                text="abstract",
                account_id="",  # Empty
                owner_space="user:u1",
                category="profile",
                context_type="MEMORY",
            )

        assert "account_id" in exc.value.missing_keys

    def test_empty_owner_space_raises_error(self):
        with pytest.raises(FilterValidationError) as exc:
            build_single_record(
                uri="ctx://test/users/u1/memories/profile",
                level=0,
                text="abstract",
                account_id="test",
                owner_space="",  # Empty
                category="profile",
                context_type="MEMORY",
            )

        assert "owner_space" in exc.value.missing_keys
