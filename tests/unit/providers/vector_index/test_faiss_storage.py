"""Verify the SQLite storage contract independently of optional native FAISS wheels."""

import os
import sqlite3
import stat
import sys
from contextlib import closing
from types import ModuleType

import pytest

from providers.vector_index.faiss_index import FaissVectorIndex


@pytest.fixture(autouse=True)
def sqlite_only(monkeypatch):
    # Opening storage needs no native search operations. Run these checks in CI without [faiss].
    monkeypatch.setitem(sys.modules, "faiss", ModuleType("faiss"))


def test_manual_initialization_requires_sqlite_json(tmp_path, monkeypatch):
    connect = sqlite3.connect

    def without_extract(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.create_function("json_extract", 2, None)
        return db

    monkeypatch.setattr(sqlite3, "connect", without_extract)
    with pytest.raises(RuntimeError, match="json_extract"):
        FaissVectorIndex(str(tmp_path), 3)
    assert not (tmp_path / "index.sqlite3").exists()


def test_does_not_initialize_an_unrelated_database(tmp_path):
    database = tmp_path / "index.sqlite3"
    database.touch(mode=0o600)
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE documents (body TEXT)")
    with pytest.raises(ValueError, match="state is missing"):
        FaissVectorIndex.validate_storage(tmp_path, 3)
    with pytest.raises(ValueError, match="state is missing"):
        FaissVectorIndex(str(tmp_path), 3)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT name FROM sqlite_master").fetchall() == [("documents",)]


@pytest.mark.parametrize("loss", ["DELETE FROM index_state", "DROP TABLE index_state"])
def test_missing_identity_cannot_rebind_existing_records(tmp_path, loss):
    database = tmp_path / "index.sqlite3"
    with closing(FaissVectorIndex(str(tmp_path), 3)):
        pass
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "INSERT INTO records(account_id,id,owner_space,uri,level,text,filters,metadata,embedding) "
            "VALUES ('tenant','id','user:u','ctx://tenant/memory',0,'keep','{}','{}',?)",
            (bytes(12),),
        )
        db.execute(loss)

    with pytest.raises(ValueError, match="state is missing"):
        FaissVectorIndex.validate_storage(tmp_path, 4)
    with pytest.raises(ValueError, match="state is missing"):
        FaissVectorIndex(str(tmp_path), 4)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT text FROM records").fetchall() == [("keep",)]
        if loss.startswith("DELETE"):
            assert db.execute("SELECT * FROM index_state").fetchall() == []
        else:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='index_state'").fetchone()


@pytest.mark.skipif(os.name != "posix", reason="POSIX filesystem permissions")
@pytest.mark.parametrize("onboard", [False, True])
def test_private_index_files_with_default_umask(tmp_path, onboard):
    directory = tmp_path / "new" / "index"
    previous = os.umask(0o022)
    try:
        if onboard:
            FaissVectorIndex.validate_storage(directory, 3)
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
            assert not list(directory.iterdir())
        with closing(FaissVectorIndex(str(directory), 3)):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
            for suffix in ("", "-wal", "-shm"):
                assert stat.S_IMODE((directory / ("index.sqlite3" + suffix)).stat().st_mode) == 0o600
            FaissVectorIndex.validate_storage(directory, 3)
    finally:
        os.umask(previous)


@pytest.mark.skipif(os.name != "posix", reason="POSIX filesystem permissions")
@pytest.mark.parametrize("name", [".", "index.sqlite3", "index.sqlite3-wal", "index.sqlite3-shm"])
def test_rejects_shared_storage_without_changing_it(tmp_path, name):
    directory = tmp_path / "index"
    directory.mkdir(mode=0o700)
    target = directory / name
    if target != directory:
        target.touch(mode=0o600)
    mode = 0o755 if target == directory else 0o644
    target.chmod(mode)
    with pytest.raises(ValueError, match="private"):
        FaissVectorIndex.validate_storage(directory, 3)
    with pytest.raises(ValueError, match="private"):
        FaissVectorIndex(str(directory), 3)
    assert stat.S_IMODE(target.stat().st_mode) == mode
