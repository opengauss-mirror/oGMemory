"""Shared migration admission contract, exercised against actual vector stores."""

import os
import uuid
from contextlib import closing

import pytest

from core.models import IndexRecord
from providers.unified_config import OgMemConfig

pytestmark = pytest.mark.integration


@pytest.fixture(
    params=os.environ.get("MIGRATION_CONTRACT_BACKENDS", "opengauss,chroma,milvus,faiss").split(",")
)
def vector_target(request, tmp_path):
    backend = request.param
    cfg = OgMemConfig(
        provider="mock",
        vector_db_type=backend,
        opengauss_dimension=3,
        chroma_persist_directory=str(tmp_path / "chroma"),
    )
    database = None
    if backend == "opengauss":
        admin = os.environ.get("MIGRATION_TEST_ADMIN_DSN")
        if not admin:
            pytest.skip("MIGRATION_TEST_ADMIN_DSN required")
        import psycopg2
        from psycopg2.extensions import make_dsn

        database = "migration_contract_" + uuid.uuid4().hex
        with closing(psycopg2.connect(admin)) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                suffix = (
                    " DBCOMPATIBILITY 'PG'"
                    if os.environ.get("MIGRATION_TEST_DIALECT") == "opengauss"
                    else ""
                )
                cur.execute(f"CREATE DATABASE {database}{suffix}")
        cfg.opengauss_connection_string = make_dsn(admin, dbname=database)
        cfg.vector_db_dialect = os.environ.get("MIGRATION_TEST_DIALECT", "postgresql")
    elif backend == "chroma":
        pytest.importorskip("chromadb")
    elif backend == "faiss":
        pytest.importorskip("faiss")
        cfg.faiss_persist_directory = str(tmp_path / "faiss")
    elif backend == "milvus":
        pytest.importorskip("pymilvus")
        if not os.environ.get("OGMEM_TEST_MILVUS_URI"):
            pytest.skip("OGMEM_TEST_MILVUS_URI required")
        cfg.milvus_uri = os.environ["OGMEM_TEST_MILVUS_URI"]
        cfg.milvus_token = os.environ.get("MILVUS_TOKEN", "")
        cfg.milvus_collection_name = "migration_contract_" + uuid.uuid4().hex
    else:
        pytest.fail("unknown contract backend")
    opened = []

    def create(dimension=3):
        cfg.opengauss_dimension = dimension
        index = cfg.to_provider_config().create_vector_index()
        opened.append(index)
        return index

    try:
        yield create
    finally:
        if backend == "milvus" and opened:
            opened[0]._client.drop_collection(collection_name=cfg.milvus_collection_name)
        for index in opened:
            close = getattr(index, "close", None)
            if close:
                close()
        if database:
            with closing(psycopg2.connect(admin)) as conn:
                conn.autocommit = True
                with conn.cursor() as cur:
                    cur.execute(f"DROP DATABASE {database}")


def record():
    return IndexRecord(
        "contract",
        "ctx://acme/resources/document",
        0,
        "full index text " * 40,
        {
            "account_id": "acme",
            "owner_space": "resource:acme",
            "category": "document",
            "context_type": "RESOURCE",
            "resource_type": "code_chunk",
        },
        {
            "_embedding": [1.0, 0.0, 0.0],
            "abstract": "summary",
            "parent_uri": "ctx://acme/resources/",
            "canonical_revision": 2,
            "grounding": [{"uri": "ctx://acme/resources/evidence"}],
        },
    )


def test_shared_record_and_empty_target_contract(vector_target):
    index = vector_target()
    index.check_migration_target()
    original = record()
    index.upsert([original])
    restored = index.get_record(original.id, account_id="acme")
    assert (restored.id, restored.uri, restored.level, restored.text) == (
        original.id,
        original.uri,
        original.level,
        original.text,
    )
    assert all(restored.filters.get(k) == v for k, v in original.filters.items())
    for key in ("abstract", "parent_uri", "canonical_revision", "grounding"):
        assert restored.metadata[key] == original.metadata[key]
    assert index.search_by_vector([1.0, 0.0, 0.0], original.filters, 10)
    assert not index.search_by_vector(
        [1.0, 0.0, 0.0], {**original.filters, "account_id": "other"}, 10
    )
    with pytest.raises(ValueError, match="not empty"):
        index.check_migration_target()


def test_shared_retained_schema_dimension_contract(vector_target):
    index = vector_target()
    index.upsert([record()])
    index.delete(["contract"], account_id="acme")
    assert index.count({"account_id": "acme"}) == 0
    with pytest.raises(ValueError, match="dimension|schema"):
        incompatible = vector_target(4)
        incompatible.check_migration_target()



def test_vector_backup_restores_original_records_and_embeddings(vector_target, tmp_path):
    from dataclasses import replace

    from providers.vector_index.opengauss_index import OpenGaussVectorIndex
    from service.migration.vector_backup import VectorBackup

    index = vector_target()
    original = record()
    index.upsert([original])
    legacy_node_id = None
    if isinstance(index, OpenGaussVectorIndex):
        original.filters["space_id"] = str(uuid.uuid4())
        index.upsert([original])
        legacy_node_id = str(uuid.uuid4())
        conn = index._get_connection()
        try:
            from providers.tenant_index import bind_index_scope
            bind_index_scope(conn, original.filters)
            with conn.cursor() as cur:
                cur.execute(f"UPDATE {index._table_name} SET space_id=NULL WHERE id=%s", (original.id,))
                cur.execute("CREATE TABLE context_nodes (uri TEXT, account_id TEXT, node_id UUID)")
                cur.execute("INSERT INTO context_nodes VALUES (%s,%s,%s)",
                            (original.uri, original.filters["account_id"], legacy_node_id))
            conn.commit()
        finally:
            index._return_connection(conn)
        assert index.migrate_legacy_rows()
        assert index.get_record(original.id, account_id="acme").metadata["node_id"] == legacy_node_id
        assert index.get_records([original.id], account_id="acme")[0].metadata["node_id"] == legacy_node_id
        assert not index.search_by_vector([1.0, 0.0, 0.0], original.filters, 10)
        broad = {k: v for k, v in original.filters.items() if k != "space_id"}
        hits = index.search_by_vector([1.0, 0.0, 0.0], broad, 10)
        assert hits[0].metadata["node_id"] == legacy_node_id
    backup = VectorBackup(index)
    path = tmp_path / "vectors.sqlite"
    manifest = backup.capture(path)
    stored = index.get_record(original.id, account_id="acme")
    index.delete([original.id], account_id="acme")
    index.upsert([replace(original, id="new", text="new")])
    backup.restore(path, manifest)
    assert index.get_record("new", account_id="acme") is None
    if legacy_node_id is not None:
        assert not index.search_by_vector([1.0, 0.0, 0.0], original.filters, 10)
        broad = {k: v for k, v in original.filters.items() if k != "space_id"}
        hits = index.search_by_vector([1.0, 0.0, 0.0], broad, 10)
        assert hits[0].metadata["node_id"] == legacy_node_id
    assert index.get_record(original.id, account_id="acme") == stored


@pytest.mark.parametrize("vector_target", ["faiss"], indirect=True)
def test_faiss_restore_reopens_same_store_and_preserves_tenant_keys(vector_target, tmp_path):
    from dataclasses import replace

    from service.migration.package import PackageError
    from service.migration.vector_backup import VectorBackup

    index = vector_target()
    first = record()
    second = replace(first, text="other document", uri="ctx://other/resources/document",
                     filters={"account_id": "other", "owner_space": "resource:other"},
                     metadata={"_embedding": [0., 2., 0.]})
    index.upsert([first, second])
    path = tmp_path / "vectors.sqlite"
    manifest = VectorBackup(index).capture(path)
    index.close()

    reopened = vector_target()
    reopened.upsert([replace(first, id="imported"), replace(second, id="imported"),
                     replace(first, text="updated")])
    VectorBackup(reopened).restore(path, manifest)
    assert reopened.count() == 2
    for row in (first, second):
        assert reopened.get_record(row.id, account_id=row.filters["account_id"]) == row
    reopened.close()

    # Reusing the same directory name must not authorize restoring into a new store.
    (tmp_path / "faiss").rename(tmp_path / "original")
    replacement = vector_target()
    replacement.upsert([replace(first, text="replacement")])
    with pytest.raises(PackageError, match="target differs"):
        VectorBackup(replacement).restore(path, manifest)
    assert replacement.get_record(first.id, account_id="acme").text == "replacement"


@pytest.mark.parametrize("vector_target", ["milvus"], indirect=True)
@pytest.mark.parametrize("legacy", [False, True], ids=["tenant-keys", "legacy-id-keys"])
def test_milvus_restore_matches_each_tenants_record(vector_target, tmp_path, legacy):
    import sqlite3
    from dataclasses import replace

    from service.migration.durability import file_digest
    from service.migration.vector_backup import VectorBackup, _encode

    index = vector_target()
    first = record()
    second = replace(first, id="other-key" if legacy else first.id, text="other document",
                     uri="ctx://other/resources/document",
                     filters={"account_id": "other", "owner_space": "resource:other"},
                     metadata={"_embedding": [0., 1., 0.]})
    index.upsert([first, second])
    stored = list(index.iter_recovery_records())
    assert len(stored) == 2
    backup = VectorBackup(index)
    path = tmp_path / "vectors.sqlite"
    if legacy:
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE records (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            db.executemany("INSERT INTO records VALUES (?, ?)", [(r.id, _encode(r)) for r in stored])
            db.commit()
        manifest = {"resource": index.migration_identity(), "records": len(stored), "sha256": file_digest(path)}
    else:
        manifest = backup.capture(path)
    index.upsert([replace(first, id="imported"), replace(second, id="imported"),
                  replace(first, text="updated")])
    backup.restore(path, manifest)
    assert index.migration_record_count() == 2
    for row in stored:
        assert index.get_record(row.id, account_id=row.filters["account_id"]) == row
