"""Exact filtered ranking against persisted Chroma vectors."""

import subprocess
import sys
import textwrap

import pytest

from core.errors import RetrievalSearchError
from core.models import IndexRecord
from providers.vector_index.chroma_index import ChromaVectorIndex


@pytest.mark.parametrize("size", [2, 1003])
def test_exact_filtered_ranking_across_pages(tmp_path, size):
    pytest.importorskip("chromadb")
    index = ChromaVectorIndex(persist_directory=str(tmp_path), dimension=2)
    records = [
        IndexRecord(str(i), f"ctx://acct/items/{i}", 2, f"item {i}",
                    {"account_id": "acct", "owner_space": "agent:agent"},
                    {"_embedding": [1.0, float(size - i)]})
        for i in range(size)
    ]
    records.append(IndexRecord("other", "ctx://other/item", 2, "other tenant",
                               {"account_id": "other", "owner_space": "agent:agent"},
                               {"_embedding": [1.0, 0.0]}))
    index.upsert(records)
    where = index._build_where({"account_id": "acct", "owner_space": "agent:agent", "level": 2})
    with index._locked():
        result = index._exact_filtered_query([1.0, 0.0], where, 2)
    assert result["ids"] == [[str(size - 1), str(size - 2)]]
    assert result["distances"][0] == pytest.approx([1 - 1 / 2**0.5, 1 - 1 / 5**0.5])
    assert result["documents"] == [[f"item {size - 1}", f"item {size - 2}"]]
    assert [row["account_id"] for row in result["metadatas"][0]] == ["acct", "acct"]


@pytest.mark.parametrize("resource_type", [None, "code_chunk"])
def test_record_filters_survive_persistent_roundtrip(tmp_path, resource_type):
    pytest.importorskip("chromadb")
    filters = {"account_id": "acct", "owner_space": "user:alice",
               "category": "document", "context_type": "RESOURCE"}
    if resource_type:
        filters["resource_type"] = resource_type
    index = ChromaVectorIndex(persist_directory=str(tmp_path), dimension=2)
    record = IndexRecord("contract", "ctx://acct/resources/document", 0, "document", filters,
                         {"_embedding": [1.0, 0.0], "category": "stale", "context_type": "MEMORY"})
    index.upsert([record])
    reopened = ChromaVectorIndex(persist_directory=str(tmp_path), dimension=2)
    restored = reopened.get_record(record.id)
    assert restored.filters == filters
    assert restored.text == record.text
    assert len(reopened.search_by_vector([1.0, 0.0], filters, 10)) == 1


def test_warm_reader_returns_scoped_hits_or_reports_stale_ids_after_external_write(tmp_path):
    pytest.importorskip("chromadb")
    reader = ChromaVectorIndex(persist_directory=str(tmp_path), dimension=2)
    filters = {"account_id": "acct", "owner_space": "user:alice"}
    reader.upsert([IndexRecord("old", "ctx://acct/items/old", 2, "old", filters,
                               {"_embedding": [0.0, 1.0]})])
    assert [hit.uri for hit in reader.search_by_vector([1.0, 0.0], filters, 4)] == [
        "ctx://acct/items/old",
    ]

    subprocess.run(
        [sys.executable, "-c", textwrap.dedent("""
            import sys

            from core.models import IndexRecord
            from providers.vector_index.chroma_index import ChromaVectorIndex

            writer = ChromaVectorIndex(persist_directory=sys.argv[1], dimension=2)
            writer.upsert([
                IndexRecord("new", "ctx://acct/items/new", 2, "new",
                            {"account_id": "acct", "owner_space": "user:alice"},
                            {"_embedding": [1.0, 0.0]}),
                IndexRecord("other-tenant", "ctx://other/items/secret", 2, "other tenant",
                            {"account_id": "other", "owner_space": "user:alice"},
                            {"_embedding": [1.0, 0.0]}),
                IndexRecord("other-owner", "ctx://acct/items/secret", 2, "other owner",
                            {"account_id": "acct", "owner_space": "user:bob"},
                            {"_embedding": [1.0, 0.0]}),
            ])
            filters = {"account_id": "acct", "owner_space": "user:alice"}
            assert [hit.uri for hit in writer.search_by_vector([1.0, 0.0], filters, 4)] == [
                "ctx://acct/items/new", "ctx://acct/items/old",
            ]
        """), str(tmp_path)],
        check=True, timeout=30,
    )

    try:
        hits = reader.search_by_vector([1.0, 0.0], filters, 4)
    except RetrievalSearchError as exc:
        assert "Chroma could not resolve persisted vector IDs" in str(exc)
    else:
        assert [hit.uri for hit in hits] == ["ctx://acct/items/new", "ctx://acct/items/old"]
