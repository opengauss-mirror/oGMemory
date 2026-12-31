"""Local FAISS retrieval against real, persisted records."""

import multiprocessing
import weakref
from contextlib import closing
from dataclasses import replace

import pytest

from core.models import IndexRecord
from core.tenant_scope import DBTenantScope, tenant_scope
from providers.vector_index.faiss_index import FaissVectorIndex

pytestmark = pytest.mark.integration
pytest.importorskip("faiss")

SCOPE = {"account_id": "acme", "owner_space": "user:alice"}
QUERY = [7.0, 0.0]


def _record(path, vector=(1.0, 0.0), *, account="acme", user="alice", level=0):
    uri = f"ctx://{account}/users/{user}/memories/{path}"
    return IndexRecord(
        id=IndexRecord.generate_id(uri, level),
        uri=uri,
        level=level,
        text=f"Details for {path}",
        filters={
            "account_id": account,
            "owner_space": f"user:{user}",
            "context_type": "MEMORY",
            "category": "preference",
        },
        metadata={
            "_embedding": list(vector),
            "parent_uri": uri.rsplit("/", 1)[0] + "/",
            "abstract": path,
        },
    )


@pytest.fixture
def index(tmp_path):
    with closing(FaissVectorIndex(persist_directory=str(tmp_path), dimension=2)) as index:
        yield index


def test_scoped_top_k_uses_cosine_and_prefilters_before_truncating(index):
    best = _record("preferences/best", [4.0, 3.0])
    second = _record("preferences/second", [30.0, 40.0], level=2)
    excluded = _record("preferences/other-category")
    excluded.filters["category"] = "event"
    # All excluded records outrank both allowed results, even with a large overfetch.
    index.upsert(
        [
            *[_record(f"preferences/{i}", account="other") for i in range(256)],
            _record("preferences/private", user="bob"),
            _record("preferences/overview", level=1),
            _record("events/wrong-directory"),
            excluded,
            second,
            best,
        ]
    )
    filters = {
        "account_id": "acme",
        "owner_space": ["user:alice", "agent:helper"],
        "category": ["preference"],
        "level": [0, 2],
        "memory_directory": ["preferences"],
    }
    hits = index.search_by_vector(QUERY, filters, 2)
    assert [hit.uri for hit in hits] == [best.uri, second.uri]
    assert [hit.score for hit in hits] == pytest.approx([0.8, 0.6])
    assert [hit.level for hit in hits] == [0, 2]
    assert hits[0].owner_space == "user:alice"
    assert hits[0].abstract == "preferences/best"
    assert "_embedding" not in hits[0].metadata
    assert not index.search_by_vector(QUERY, {**filters, "category": []}, 2)


def test_children_exclude_descendants_and_other_parents_before_ranking(index):
    child = _record("preferences/child", [3.0, 4.0])
    index.upsert([child, _record("preferences/child/grandchild"), _record("events/sibling")])
    parent = child.metadata["parent_uri"]
    hits = index.search_children(parent, QUERY, SCOPE, 1)
    assert [(hit.uri, hit.parent_uri) for hit in hits] == [(child.uri, parent)]


def test_reopen_preserves_complete_record_and_original_embedding(tmp_path):
    original = _record("preferences/coffee", [3.0, 4.0])
    original.text = "喜欢咖啡。" * 100
    original.metadata["grounding"] = [{"uri": "ctx://acme/resources/menu", "line": 3}]
    with closing(FaissVectorIndex(persist_directory=str(tmp_path), dimension=2)) as writer:
        writer.upsert([original, _record("preferences/coffee", level=2)])
        writer.search_by_vector(QUERY, SCOPE, 2)
    with closing(FaissVectorIndex(persist_directory=str(tmp_path), dimension=2)) as reader:
        assert reader.get_record(original.id, account_id="other") is None
        restored = reader.get_record(original.id, account_id="acme")
        assert restored.text == original.text
        assert restored.filters == original.filters
        assert restored.metadata["_embedding"] == [3.0, 4.0]
        light = reader.get_record(original.id, account_id="acme", include_embedding=False)
        assert "_embedding" not in light.metadata
        assert light.metadata["grounding"] == original.metadata["grounding"]
        assert light.text == original.text
        assert reader.get_embeddings(
            [original.uri], SCOPE, expected_texts={original.uri: original.text}
        ) == {original.uri: [3.0, 4.0]}
        assert not reader.get_embeddings(
            [original.uri], SCOPE, expected_texts={original.uri: "stale source"}
        )


def test_scoped_deletes_preserve_other_owners_and_tenants(index):
    alice = _record("preferences/coffee")
    bob = _record("preferences/coffee", user="bob")
    other = _record("preferences/coffee", account="other")
    index.upsert([alice, bob, other])
    index.delete([alice.id], account_id="other")
    assert index.count(SCOPE) == 1
    assert index.delete_by_owner_space("acme", "user:alice") == 1
    assert not index.search_by_vector(QUERY, SCOPE, 1)
    assert index.get_record(bob.id, account_id="acme") is not None
    assert index.delete_account_data("acme") == 1
    assert index.count({"account_id": "acme"}) == 0
    assert index.search_by_vector(QUERY, other.filters, 1)[0].uri == other.uri


def test_strict_scope_restricts_implicit_reads_and_deletes(index):
    alice = _record("preferences/coffee")
    bob = _record("preferences/coffee", user="bob")
    index.upsert([alice, bob])
    with tenant_scope(DBTenantScope("acme", "strict", ("user:alice",))):
        assert index.count() == 1
        assert index.get_record(bob.id) is None
        with pytest.raises(PermissionError):
            index.search_by_vector(QUERY, bob.filters, 1)
        with pytest.raises(PermissionError):
            index.delete_recovery_records([(bob.id, "acme")])
        with pytest.raises(PermissionError):
            index.upsert([replace(alice, id=bob.id)])
        index.delete([bob.id])
    assert index.count() == 2


@pytest.mark.parametrize("role", ["tenant_admin", "system_worker"])
def test_account_delete_is_all_or_nothing(index, role):
    index.upsert(
        [
            _record("events/a"),
            _record("events/b", user="bob"),
            _record("events/c", account="other"),
        ]
    )
    with tenant_scope(DBTenantScope("acme", "strict", ("user:alice",))):
        with pytest.raises(PermissionError):
            index.delete_account_data("acme")
    with tenant_scope(DBTenantScope("acme", role)):
        with pytest.raises(PermissionError):
            index.delete_account_data("other")
        assert index.delete_account_data("acme") == 2
    assert index.count() == index.count({"account_id": "other"}) == 1


@pytest.mark.parametrize("kind", ["user", "agent"])
def test_legacy_and_canonical_owners_share_reads_and_deletes(index, kind):
    canonical, legacy = f"{kind}:alice", f"{kind}_alice"
    old = _record("events/old")
    old.filters["owner_space"] = legacy
    new = _record("events/new")
    new.filters["owner_space"] = canonical
    index.upsert([_record("events/other", user="bob"), _record("events/a", account="other")])
    with tenant_scope(DBTenantScope("acme", "strict", (canonical,))):
        index.upsert([old, new])
        assert index.count() == 2
        assert index.get_record(old.id) == old
        for owner in [legacy, canonical, [legacy, canonical]]:
            scope = {**SCOPE, "owner_space": owner}
            hits = index.search_by_vector(QUERY, scope, 10)
            assert {hit.uri for hit in hits} == {old.uri, new.uri}
            assert set(index.get_embeddings([old.uri, new.uri], scope)) == {old.uri, new.uri}
        assert index.delete_by_owner_space("acme", canonical) == 2
        assert not index.count()
    assert index.count() == 2


@pytest.mark.parametrize("external", [False, True])
def test_last_delete_releases_warm_index_and_allows_repopulation(index, tmp_path, external):
    item = _record("events/warm")
    index.upsert([item])
    assert index.search_by_vector(QUERY, SCOPE, 1)
    # Dropping all the vectors with remove_ids alone can retain the native allocation.
    old = weakref.ref(index._index)
    if external:
        with closing(FaissVectorIndex(str(tmp_path), 2)) as writer:
            writer.delete_account_data("acme")
        assert not index.search_by_vector(QUERY, SCOPE, 1)
    else:
        index.delete([item.id], account_id="acme")
    assert old() is None
    index.upsert([_record("events/new", [3, 4])])
    assert index.search_by_vector(QUERY, SCOPE, 1)[0].score == pytest.approx(0.6)


def test_unscoped_delete_rejects_duplicate_logical_id(index):
    first = _record("events/one")
    second = replace(_record("events/two", account="other"), id=first.id)
    index.upsert([first, second])
    with pytest.raises(ValueError, match="ambiguous"):
        index.delete([first.id])
    index.delete([first.id], account_id="acme")
    assert index.get_record(second.id, account_id="other") == second


def test_memory_retrieval_through_configured_provider(tmp_path):
    from core.models import ContextNode, RequestContext, TypedQuery
    from index.index_record_builder import build_index_records
    from providers.unified_config import OgMemConfig
    from retrieval.seed_retriever import SeedRetriever

    cfg = OgMemConfig(
        provider="mock",
        vector_db_type="faiss",
        opengauss_dimension=64,
        faiss_persist_directory=str(tmp_path),
    ).to_provider_config()
    embedder = cfg.create_embedder()
    ctx = RequestContext("acme", "alice", "helper", "s", "t", visible_owner_spaces=("user:alice",))
    node = ContextNode(
        "ctx://acme/users/alice/memories/preferences/coffee",
        "MEMORY",
        "preference",
        0,
        "user:alice",
        "Coffee",
        "",
        "I like black coffee with breakfast.",
    )
    records = build_index_records(node)
    vectors = embedder.embed_texts([r.text for r in records])
    for record, vector in zip(records, vectors, strict=True):
        record.metadata["_embedding"] = vector
    with closing(cfg.create_vector_index()) as writer:
        writer.upsert(records)
    with closing(cfg.create_vector_index()) as reader:
        query = TypedQuery(node.content, "MEMORY", ["preference"], **SCOPE)
        result = SeedRetriever(reader, embedder).search(query, ctx)
    assert result.initial_candidates[0].uri == node.uri + "/content.md"
    assert result.initial_candidates[0].score == pytest.approx(1.0)


def test_refresh_keeps_survivors_aligned_across_updates_and_delete_all(index):
    records = [_record(f"preferences/{i}", [1.0, float(i)]) for i in range(5)]
    index.upsert(records)
    assert index.search_by_vector(QUERY, SCOPE, 1)[0].uri == records[0].uri
    index.delete([records[0].id, records[2].id], account_id="acme")
    index.upsert([_record("preferences/1", [0, 1]), _record("preferences/5", [1, 0])])
    hits = index.search_by_vector(QUERY, SCOPE, 5)
    assert [h.abstract for h in hits] == [f"preferences/{i}" for i in (5, 3, 4, 1)]
    index.delete_account_data("acme")
    index.upsert([_record("preferences/6", [3, 4])])
    (hit,) = index.search_by_vector(QUERY, SCOPE, 5)
    assert hit.abstract == "preferences/6"
    assert hit.score == pytest.approx(0.6)


@pytest.mark.parametrize("vector", [None, [1.0], [0.0, 0.0], [float("nan"), 0.0]])
def test_invalid_batch_does_not_partially_overwrite_valid_records(index, vector):
    original = _record("preferences/coffee")
    index.upsert([original])
    invalid = _record("preferences/tea")
    invalid.metadata["_embedding"] = vector
    with pytest.raises(ValueError):
        index.upsert([_record("preferences/coffee", [3.0, 4.0]), invalid])
    assert index.count(SCOPE) == 1
    assert index.search_by_vector(QUERY, SCOPE, 1)[0].score == pytest.approx(1.0)


@pytest.mark.parametrize("key", ["account_id", "owner_space"])
def test_reject_missing_tenant_identity(index, key):
    invalid = _record("preferences/coffee")
    del invalid.filters[key]
    with pytest.raises(ValueError):
        index.upsert([invalid])


def _replace_in_process(directory):
    with closing(FaissVectorIndex(persist_directory=directory, dimension=2)) as writer:
        writer.delete([_record("preferences/removed").id], account_id="acme")
        writer.upsert(
            [
                _record("preferences/edited", [3.0, 4.0]),
                _record("preferences/new", [4.0, 3.0]),
            ]
        )


def test_warm_reader_sees_other_process_changes_even_when_count_is_unchanged(index, tmp_path):
    removed = _record("preferences/removed", [3.0, 4.0])
    edited = _record("preferences/edited")
    index.upsert([removed, edited])
    assert index.search_by_vector(QUERY, SCOPE, 1)[0].uri == edited.uri
    worker = multiprocessing.get_context("spawn").Process(
        target=_replace_in_process, args=(str(tmp_path),)
    )
    worker.start()
    worker.join(30)
    if worker.is_alive():
        worker.terminate()
        worker.join(5)
        pytest.fail("FAISS writer timed out")
    assert worker.exitcode == 0
    hits = index.search_by_vector(QUERY, SCOPE, 5)
    assert [hit.uri for hit in hits] == [_record("preferences/new").uri, edited.uri]
    assert [hit.score for hit in hits] == pytest.approx([0.8, 0.6])
    assert index.get_record(removed.id, account_id="acme") is None
