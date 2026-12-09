"""Real Milvus acceptance. Set OGMEM_TEST_MILVUS_URI to opt in.

Only a UUID-named collection created by this test is removed during cleanup.
"""

import json
import os
from uuid import uuid4

import pytest

from core.models import IndexRecord
from providers.vector_index.milvus_index import MilvusVectorIndex

pytestmark = pytest.mark.integration


@pytest.fixture
def index():
    uri = os.environ.get("OGMEM_TEST_MILVUS_URI")
    if not uri:
        pytest.skip("OGMEM_TEST_MILVUS_URI required for real Milvus acceptance")
    pytest.importorskip("pymilvus")
    obj = MilvusVectorIndex(
        uri=uri,
        token=os.environ.get("MILVUS_TOKEN", ""),
        collection_name="ogmemory_acceptance_" + uuid4().hex,
        dimension=3,
    )
    try:
        yield obj
    finally:
        obj._client.drop_collection(collection_name=obj._collection_name)
        obj.close()


def make_record(name, account="a", owner="user:u", directory="entities", vector=None, level=0):
    uri = f"ctx://{account}/users/u/memories/{directory}/{name}"
    return IndexRecord(
        id=IndexRecord.generate_id(uri, level),
        uri=uri,
        level=level,
        text="text " + name,
        filters={"account_id": account, "owner_space": owner},
        metadata={
            "_embedding": vector or [1.0, 0.0, 0.0],
            "abstract": "summary " + name,
            "parent_uri": f"ctx://{account}/parent",
            "category": "entity",
            "context_type": "MEMORY",
            "grounding": [{"source": name}],
        },
    )


def test_real_milvus_lifecycle_isolation_and_reconnect(index):
    target = make_record("target", vector=[0.8, 0.2, 0.0])
    other = make_record("other", account="b")
    outsider = make_record("outsider", owner="user:other")
    wrong_directory = make_record("preference", directory="preferences")
    content = make_record("target", vector=[0.8, 0.2, 0.0], level=2)
    index.upsert([target, other, outsider, wrong_directory, content])
    index.upsert([target])
    assert index.count({"account_id": "a"}) == 4
    scope = {
        "account_id": "a",
        "owner_space": "user:u",
        "level": 0,
        "memory_directory": ["entities"],
    }
    # Closer vectors belong to other scopes; filtering must happen before top_k.
    hits = index.search_by_vector([1.0, 0.0, 0.0], scope, 1)
    assert [hit.uri for hit in hits] == [target.uri]
    assert hits[0].score > 0.9
    assert hits[0].metadata["grounding"] == [{"source": "target"}]
    assert index.search_children("ctx://a/parent", [1.0, 0.0, 0.0], scope, 1)[0].uri == target.uri
    assert index.search_children("ctx://missing", [1.0, 0.0, 0.0], scope, 1) == []
    assert index.search_by_vector([1.0, 0.0, 0.0], {**scope, "memory_directory": []}, 1) == []
    assert index.count({"account_id": "b"}) == 1
    assert index.get_record(target.id, account_id="a").text == target.text
    assert index.get_embeddings([target.uri], scope, expected_texts={target.uri: "stale"}) == {}
    assert index.get_embeddings([target.uri], scope, expected_texts={target.uri: target.text})[
        target.uri
    ][0] == pytest.approx(0.8)
    target.text = "updated text"
    index.upsert([target])
    assert index.count({"account_id": "a"}) == 4
    assert index.get_record(target.id, account_id="a").text == "updated text"
    connection = dict(
        uri=os.environ["OGMEM_TEST_MILVUS_URI"],
        token=os.environ.get("MILVUS_TOKEN", ""),
        collection_name=index._collection_name,
        dimension=3,
    )
    reopened = MilvusVectorIndex(**connection)
    try:
        assert reopened.count({"account_id": "a"}) == 4
        assert reopened.search_by_vector([1.0, 0.0, 0.0], scope, 1)[0].uri == target.uri
    finally:
        reopened.close()
    with pytest.raises(ValueError, match="schema/dimension"):
        MilvusVectorIndex(**{**connection, "dimension": 4})
    assert index.delete_by_owner_space("a", "user:other") == 1
    assert index.count({"account_id": "b"}) == 1
    assert index.delete_account_data("a") == 3
    assert index.count({"account_id": "b"}) == 1
    index.delete([other.id, "nonexistent"], account_id="b")
    assert index.count({"account_id": "b"}) == 0


def test_real_filter_escaping_and_code_metadata(index):
    item = make_record("code", account='quoted"account')
    item.metadata.update(resource_type="code", chunk_key="chunk-one", language="python")
    index.upsert([item])
    hits = index.search_by_vector(
        [1.0, 0.0, 0.0], {**item.filters, "resource_type": "code"}, 1
    )
    assert hits[0].metadata["chunk_key"] == "chunk-one"
    assert index.search_by_vector([1.0, 0.0, 0.0], {**item.filters, "account_id": 'other"account'}, 1) == []
    assert index.count({**item.filters, "resource_type": "code"}) == 1


def test_real_paged_embedding_reads_and_owner_cleanup(index):
    records = [make_record(f"paged-{number}") for number in range(1005)]
    index.upsert(records)
    assert index.count({"account_id": "a"}) == 1005
    vectors = index.get_embeddings([record.uri for record in records], {"account_id": "a"})
    assert len(vectors) == 1005
    assert index.delete_by_owner_space("a", "user:u") == 1005
    assert index.count({"account_id": "a"}) == 0


def test_real_restart_repairs_missing_index_without_losing_data(index):
    item = make_record("recover-index")
    index.upsert([item])
    index._client.release_collection(collection_name=index._collection_name, timeout=30)
    index._client.drop_index(
        collection_name=index._collection_name, index_name="embedding", timeout=30
    )
    reopened = MilvusVectorIndex(
        uri=os.environ["OGMEM_TEST_MILVUS_URI"],
        token=os.environ.get("MILVUS_TOKEN", ""),
        collection_name=index._collection_name,
        dimension=3,
    )
    try:
        assert reopened.count(item.filters) == 1
        assert reopened.search_by_vector([1.0, 0.0, 0.0], item.filters, 1)[0].uri == item.uri
    finally:
        reopened.close()


def test_real_concurrent_first_startup(index):
    from concurrent.futures import ThreadPoolExecutor

    name = "ogmemory_concurrent_" + uuid4().hex
    clients = []

    def create(_):
        return MilvusVectorIndex(
            uri=os.environ["OGMEM_TEST_MILVUS_URI"],
            token=os.environ.get("MILVUS_TOKEN", ""),
            collection_name=name,
            dimension=3,
        )

    try:
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(create, number) for number in range(4)]
            failures = []
            for future in futures:
                try:
                    clients.append(future.result())
                except Exception as exc:
                    failures.append(exc)
            assert not failures, [str(exc) for exc in failures]
        clients[0].upsert([make_record("concurrent")])
        assert all(client.count({"account_id": "a"}) == 1 for client in clients)
    finally:
        if index._client.has_collection(collection_name=name):
            index._client.drop_collection(collection_name=name)
        for client in clients:
            client.close()


def test_real_get_record_reindex_preserves_filter_only_scope(index):
    item = make_record("filter-roundtrip")
    item.filters.update(
        video_id="video-1", extractor_type="episodic_memory_generator", space_id="space-1"
    )
    # Reindexing must use persisted scalar filters without expanding the JSON payload.
    item.metadata["video_id"] = "stale"
    index.upsert([item])
    saved = index.get_record(item.id, account_id="a")
    assert saved.filters["video_id"] == "video-1"
    assert saved.metadata["video_id"] == "stale"  # Preserve the original JSON payload.
    assert saved.filters["extractor_type"] == "episodic_memory_generator"
    index.upsert([saved])
    assert index.count(item.filters) == 1
    assert index.search_by_vector([1.0, 0.0, 0.0], item.filters, 1)[0].uri == item.uri


def test_real_metadata_at_capacity_survives_read_and_reindex(index):
    import json

    item = make_record("metadata-capacity")
    item.filters.update(video_id="video-1", space_id="space-1")
    item.metadata["payload"] = ""
    metadata = {
        "abstract": item.text[:200],
        **{k: v for k, v in item.metadata.items() if k != "_embedding"},
    }
    overhead = len(json.dumps(metadata, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    item.metadata["payload"] = "x" * (65536 - overhead)
    index.upsert([item])
    for _ in range(2):
        saved = index.get_record(item.id, account_id="a")
        metadata = {k: v for k, v in saved.metadata.items() if k != "_embedding"}
        assert len(json.dumps(metadata, ensure_ascii=False).encode("utf-8")) == 65536
        assert saved.filters["space_id"] == "space-1"
        index.upsert([saved])
    assert index.count({"account_id": "a", "space_id": "space-1", "video_id": "video-1"}) == 1


def test_real_large_unicode_body_and_same_uri_multiple_records(index):
    from dataclasses import replace

    item = make_record("long-skill", level=2)
    item.text = "中🙂" * 37449
    siblings = [replace(item, id=f"unit-{n:03}", text=f"unit-{n:03}") for n in range(169)]
    index.upsert([item, *siblings])
    assert index.count(item.filters) == 170
    assert index.get_record(item.id, account_id="a").text == item.text
    assert index.get_embeddings([item.uri], {"account_id": "a"}, level=2,
                                expected_texts={item.uri: item.text})
    # The last sibling is beyond the first bounded text page for this URI.
    assert index.get_embeddings([item.uri], {"account_id": "a"}, level=2,
                                expected_texts={item.uri: siblings[-1].text})
    saved = index.get_record(item.id, account_id="a")
    index.upsert([saved])
    assert index.get_record(item.id, account_id="a").text == item.text
    index.delete([item.id], account_id="a")
    assert index.get_record(item.id, account_id="a") is None and index.count(item.filters) == 169


def test_real_scalar_index_repair_and_legacy_text_migration(index):
    item = make_record("legacy")
    index.upsert([item])
    from pymilvus import DataType, MilvusClient

    from providers.vector_index.milvus_index import _SCOPE_FIELDS, _VARCHAR_LIMITS

    name = "ogmemory_legacy_" + uuid4().hex
    client = index._client
    schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("id", DataType.VARCHAR, is_primary=True, max_length=512)
    schema.add_field("embedding", DataType.FLOAT_VECTOR, dim=3)
    schema.add_field("text", DataType.VARCHAR, max_length=65535)
    schema.add_field("metadata", DataType.JSON)
    schema.add_field("level", DataType.INT64)
    for field in _SCOPE_FIELDS:
        schema.add_field(field, DataType.VARCHAR, max_length=_VARCHAR_LIMITS[field],
                         is_partition_key=field == "account_id")
    client.create_collection(collection_name=name, schema=schema,
                             properties={"partitionkey.isolation": True})
    reopened = None
    try:
        row = client.query(collection_name=index._collection_name, filter='uri == ' + json.dumps(item.uri),
                           output_fields=["*"], consistency_level="Strong")[0]
        row = {k: v for k, v in row.items() if k != "logical_id" and not k.startswith("text_")}
        row["id"] = item.id
        client.insert(collection_name=name, data=[row])
        reopened = MilvusVectorIndex(uri=os.environ["OGMEM_TEST_MILVUS_URI"],
                                     token=os.environ.get("MILVUS_TOKEN", ""),
                                     collection_name=name, dimension=3)
        assert reopened.get_record(item.id, account_id=item.filters["account_id"]).text == item.text
        names = client.list_indexes(collection_name=name)
        fields = {client.describe_index(collection_name=name, index_name=n)["field_name"] for n in names}
        print("RESPONSE describe_index", name, sorted(fields))
        assert {"embedding", "logical_id", "account_id", "owner_space", "level", "parent_uri", "uri"} <= fields
    finally:
        if reopened:
            reopened.close()
        client.drop_collection(collection_name=name)


@pytest.mark.parametrize("check_text", [False, True])
def test_real_bulk_embedding_reads_need_one_bounded_rpc(index, monkeypatch, check_text):
    records = [make_record(f"bulk-{number}") for number in range(128)]
    index.upsert(records)
    query = index._client.query
    calls = []

    def tracked_query(**kwargs):
        calls.append(kwargs)
        return query(**kwargs)

    monkeypatch.setattr(index._client, "query", tracked_query)
    vectors = index.get_embeddings(
        [record.uri for record in records], {"account_id": "a"},
        expected_texts={record.uri: record.text for record in records} if check_text else None,
    )
    assert len(vectors) == 128
    assert len(calls) == 1
    assert calls[0]["timeout"] == index._timeout
    assert ("text" in calls[0]["output_fields"]) == check_text


def test_real_cosine_scores_remain_correct_for_safe_vector_magnitudes(index):
    import math

    records = [make_record(f"norm-{i}", vector=[magnitude, 0., 0.])
               for i, magnitude in enumerate([1e-10, 1., 1e10])]
    index.upsert(records)
    for magnitude in (1e-10, 1., 1e10):
        hits = index.search_by_vector([magnitude, 0., 0.], records[0].filters, 3)
        assert len(hits) == 3
        assert all(math.isclose(hit.score, 1., abs_tol=1e-5) for hit in hits)
    for magnitude in (1e38, 1e-30):
        with pytest.raises(ValueError, match="norm.*FLOAT32"):
            index.upsert([make_record("unsafe", vector=[magnitude, 0., 0.])])
    assert index.count(records[0].filters) == 3

@pytest.mark.parametrize("deletion", ["record", "owner", "account"])
def test_milvus_late_projection_search_delete_and_recreate(index, monkeypatch, deletion):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    old = make_record("atlas", vector=[1., 0., 0.])
    new = make_record("atlas", vector=[0., 1., 0.])
    old.text = old.metadata["abstract"] = "Monday"
    new.text = new.metadata["abstract"] = "Friday"
    entered, release = Event(), Event()
    send = index._client.upsert

    def delayed(**request):
        if request["data"][0]["text"] == "Monday":
            entered.set()
            assert release.wait(30)
            send(**request)
            raise TimeoutError("response lost after Milvus persisted the older generation")
        return send(**request)

    monkeypatch.setattr(index._client, "upsert", delayed)
    with ThreadPoolExecutor(1) as pool:
        late = pool.submit(index.upsert, [old])
        try:
            assert entered.wait(10)
            index.upsert([new])
        finally:
            release.set()
        with pytest.raises(TimeoutError, match="response lost"):
            late.result()
    scope = {"account_id": "a", "owner_space": "user:u"}
    hits = index.search_by_vector([1., 0., 0.], scope, 1)
    assert [hit.abstract for hit in hits] == ["Friday"]
    assert index.count(scope) == 1
    assert index.get_embeddings([new.uri], scope) == {new.uri: [0., 1., 0.]}
    entered.clear()
    release.clear()
    with ThreadPoolExecutor(1) as pool:
        late = pool.submit(index.upsert, [old])
        try:
            assert entered.wait(10)
            if deletion == "record":
                index.delete([old.id], account_id="a")
            elif deletion == "owner":
                assert index.delete_by_owner_space("a", "user:u") == 1
            else:
                assert index.delete_account_data("a") == 1
        finally:
            release.set()
        with pytest.raises(TimeoutError, match="response lost"):
            late.result()
    assert index.count(scope) == 0
    assert index.search_by_vector([1., 0., 0.], scope, 1) == []
    assert index.get_record(old.id, account_id="a") is None
    index.upsert([new])
    assert index.get_record(new.id, account_id="a").text == "Friday"


def test_migration_filter_contract_roundtrip(index):
    record = make_record("migration-contract")
    record.filters.update(category="document", context_type="RESOURCE", resource_type="code_chunk")
    index.upsert([record])
    restored = index.get_record(record.id, account_id="a")
    assert restored.text == record.text
    assert all(restored.filters.get(k) == v for k, v in record.filters.items())
    assert index.search_by_vector([1.0, 0.0, 0.0], record.filters, 10)
