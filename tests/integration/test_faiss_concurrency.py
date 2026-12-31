"""Concurrent cold starts against a shared local FAISS directory."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from core.models import IndexRecord
from providers.vector_index.faiss_index import FaissVectorIndex

pytestmark = pytest.mark.integration
pytest.importorskip("faiss")


def test_initialization_retries_after_a_real_sqlite_lock(tmp_path, monkeypatch):
    connect = sqlite3.connect
    (tmp_path / "index.sqlite3").touch(mode=0o600, exist_ok=False)
    with closing(connect(tmp_path / "index.sqlite3")) as blocker:
        # Hold a reservation until the first WAL transition actually fails.
        blocker.execute("BEGIN IMMEDIATE")

        class ReleaseOnContention(sqlite3.Connection):
            def execute(self, *args, **kwargs):
                try:
                    return super().execute(*args, **kwargs)
                except sqlite3.OperationalError:
                    blocker.rollback()
                    raise

        monkeypatch.setattr(
            sqlite3, "connect", lambda *a, **kw: connect(*a, factory=ReleaseOnContention, **kw)
        )
        with closing(FaissVectorIndex(str(tmp_path), 2)) as index:
            assert not blocker.in_transaction
            assert index.count() == 0


def test_concurrent_first_open_preserves_every_write(tmp_path):
    directory = tmp_path / "faiss"
    scope = {"account_id": "acme", "owner_space": "user:alice"}
    uris = [f"ctx://acme/users/alice/memories/events/{i}" for i in range(8)]
    start = Barrier(len(uris), timeout=10)

    def publish(uri):
        record = IndexRecord(
            IndexRecord.generate_id(uri, 2), uri, 2, uri, scope, {"_embedding": [1.0, 0.0]}
        )
        start.wait()
        with closing(FaissVectorIndex(str(directory), 2)) as index:
            index.upsert([record])
            return index.migration_identity()["identity"]

    with ThreadPoolExecutor(max_workers=len(uris)) as executor:
        identities = set(executor.map(publish, uris))

    with closing(sqlite3.connect(directory / "index.sqlite3")) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    with closing(FaissVectorIndex(str(directory), 2)) as reader:
        assert identities == {reader.migration_identity()["identity"]}
        hits = reader.search_by_vector([1.0, 0.0], scope, len(uris))
        assert {hit.uri for hit in hits} == set(uris)
