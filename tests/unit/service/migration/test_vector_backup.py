from dataclasses import replace
from types import SimpleNamespace

import pytest

from service.migration.package import PackageError
from service.migration.vector_backup import VectorBackup, check_vector_recovery


@pytest.mark.parametrize("backup_format", ["records", "chroma-records"])
def test_non_sql_preflight_does_not_open_vector_recovery_resources(backup_format):
    def unexpected():
        pytest.fail("non-SQL preflight must not resolve backup resources")

    index = SimpleNamespace(migration_backup_format=backup_format, migration_identity=unexpected,
                            recovery_table=unexpected)
    check_vector_recovery(index)


@pytest.fixture
def vector(tmp_path):
    pytest.importorskip("chromadb")
    from providers.vector_index.chroma_index import ChromaVectorIndex
    return ChromaVectorIndex(collection_name="backup-test", persist_directory=str(tmp_path / "chroma"), dimension=3)


from tests.migration_fixtures import record


def test_restore_actual_vectors_and_remove_imported_rows(vector, tmp_path):
    vector.upsert([record()])
    backup = VectorBackup(vector)
    path = tmp_path / "backup.sqlite"
    manifest = backup.capture(path)
    vector.upsert([replace(record(), text="changed"), replace(record(), id="imported")])
    backup.restore(path, manifest)
    assert vector.count() == 1
    assert vector.get_record("original").text == "original"
    assert vector.get_record("original").metadata["_embedding"] == [1., 0., 0.]
    backup.restore(path, manifest)  # Retry after a lost completion response.
    assert vector.count() == 1


def test_wrong_identity_and_corrupt_backup_reject_before_delete(vector, tmp_path):
    vector.upsert([record()])
    backup = VectorBackup(vector)
    path = tmp_path / "backup.sqlite"
    manifest = backup.capture(path)
    original_identity = vector.migration_identity
    vector.migration_identity = lambda: {"backend": "other"}
    with pytest.raises(PackageError, match="target differs"):
        backup.restore(path, manifest)
    vector.migration_identity = original_identity
    with path.open("ab") as stream:
        stream.write(b"corrupt")
    with pytest.raises(PackageError, match="checksum"):
        backup.restore(path, manifest)
    assert vector.count() == 1


def test_recovery_comparison_tolerates_only_vector_roundoff():
    from service.migration.vector_backup import _encode, _equivalent

    original = record()
    original.metadata['_embedding'] = [-0.5390625, -0.3359375298023224, -0.09375]
    encoded = _encode(original)
    restored = replace(original, metadata={**original.metadata,
        '_embedding': [-0.5390625, -0.3359375596046448, -0.09375]})
    assert _equivalent(encoded, restored)
    assert not _equivalent(encoded, replace(restored, text='changed'))
    assert not _equivalent(encoded, replace(restored, filters={'account_id': 'other'}))
    assert not _equivalent(encoded, replace(restored, metadata={**restored.metadata,
        'embedding_model': 'other'}))
    assert not _equivalent(encoded, replace(restored, metadata={**restored.metadata,
        '_embedding': [-0.5390625, -0.3359, -0.09375]}))


def test_legacy_sql_vector_backup_refused_before_target_access(tmp_path):
    from types import SimpleNamespace

    index = SimpleNamespace(migration_backup_format="sql-table", recovery_table=lambda: pytest.fail("unexpected target access"))
    with pytest.raises(PackageError, match="lacks physical columns"):
        VectorBackup(index).restore(tmp_path / "old.sqlite", {"records": 1})


def test_chroma_rejects_unreplayable_metadata_during_capture(vector, tmp_path):
    vector.upsert([record()])
    vector._collection.update(ids=["original"], metadatas=[{"source_revision_legacy": 3}])
    with pytest.raises(ValueError, match="cannot reproduce"):
        VectorBackup(vector).capture(tmp_path / "point.sqlite")
    assert vector.get_record("original").metadata["source_revision_legacy"] == 3


def test_chroma_rejects_missing_document_before_capture(vector, tmp_path):
    vector._collection.upsert(ids=["embedding-only"], embeddings=[[1., 0., 0.]])
    with pytest.raises(ValueError, match="requires a stored document"):
        VectorBackup(vector).capture(tmp_path / "point.sqlite")


def test_chroma_rejects_physical_uri_during_capture(vector, tmp_path):
    vector._collection.upsert(ids=["with-uri"], embeddings=[[1., 0., 0.]],
                              documents=["body"], uris=["file:///old"])
    with pytest.raises(ValueError, match="stored URI"):
        VectorBackup(vector).capture(tmp_path / "point.sqlite")


def test_legacy_chroma_manifest_rejected_before_target_write(vector, tmp_path):
    vector.upsert([record()])
    backup = VectorBackup(vector)
    path = tmp_path / "point.sqlite"
    legacy = backup.capture(path)
    del legacy["chroma_format"]
    vector._collection.update(ids=["original"], uris=["file:///legacy"])
    with pytest.raises(PackageError, match="Chroma backup format"):
        backup.restore(path, legacy)
    assert vector._collection.get(ids=["original"], include=["uris"])["uris"] == ["file:///legacy"]


def test_backup_requires_explicit_format():
    from types import SimpleNamespace

    with pytest.raises(PackageError, match="backup format"):
        VectorBackup(SimpleNamespace(iter_records=lambda: iter(())))
