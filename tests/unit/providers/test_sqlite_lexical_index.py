import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier, Event

import pytest

from core.lexical import HybridLexicalIndex, LexicalRecord
from providers.lexical_index.sqlite_index import SQLiteLexicalIndex


def _record(record_id, text, *, account="academy", owner="user:alice", directory="events", level=2):
    return LexicalRecord(
        id=record_id,
        uri=f"ctx://{account}/users/{owner.split(':')[1]}/memories/{directory}/{record_id}",
        level=level,
        text=text,
        account_id=account,
        owner_space=owner,
        metadata={"context_type": "MEMORY", "category": "event"},
    )


def _ids(index, query, **filters):
    return [hit.id for hit in index.search(query, 5, {"account_id": "academy", **filters})]


def test_sqlite_connections_open_and_write_shared_file_concurrently(tmp_path):
    path = str(tmp_path / "index.db")
    record_ids = {f"memory-{number}" for number in range(8)}
    ready = Barrier(len(record_ids), timeout=5)

    def publish(record_id):
        ready.wait()
        index = SQLiteLexicalIndex(path)
        try:
            index.upsert_many([_record(record_id, "stalagmite")])
        finally:
            index.close()

    with ThreadPoolExecutor(max_workers=len(record_ids)) as executor:
        list(executor.map(publish, record_ids))
    index = SQLiteLexicalIndex(path)
    try:
        hits = index.search("stalagmite", len(record_ids), {"account_id": "academy"})
        assert {hit.id for hit in hits} == record_ids
    finally:
        assert index.close()


def test_sqlite_fts_projections_share_live_records_and_checkpoints(tmp_path):
    path = str(tmp_path / "index.db")
    writer, reader = SQLiteLexicalIndex(path), SQLiteLexicalIndex(path)
    try:
        assert isinstance(writer, HybridLexicalIndex)
        records = [
            _record("alice", "Alpine hut in 杭州西湖"),
            _record("overview", "Alpine", level=0),
            _record("library", "Alpine", directory="knowledge"),
            _record("bob", "Alpine", owner="user:bob"),
            _record("different_account", "Alpine", account="other"),
        ]
        writer.upsert_many(records)
        assert _ids(
            reader,
            '"Alpine" OR',
            owner_space=["user:alice"],
            level=2,
            context_type="MEMORY",
            category="event",
            memory_directory=["events"],
        ) == ["alice"]
        (hit,) = reader.search("西湖", 1, {"account_id": "academy", "owner_space": "user:alice"})
        assert (hit.id, hit.metadata["uri"], hit.metadata["owner_space"]) == (
            "alice",
            records[0].uri,
            "user:alice",
        )
        assert hit.score > 0
        assert writer.replace_scopes(
            rebuild_id=writer.begin_rebuild(),
            account_id="academy",
            owner_spaces=["user:alice"],
            records=iter([_record("alice", "Coastal cabin")]),
        )
        assert reader.ready_scopes("academy", ["user:alice"]) == {"user:alice"}
        assert reader.matches_scope("academy", "user:alice", [_record("alice", "Coastal cabin")])
        assert not reader.matches_scope("academy", "user:alice", [records[0]])
        assert _ids(reader, "cabin") == ["alice"]
        assert _ids(reader, "Alpine") == ["bob"]
        assert writer.close()
        restarted = SQLiteLexicalIndex(path)
        try:
            assert restarted.ready_scopes("academy", ["user:alice"]) == {"user:alice"}
            restarted.upsert_many([_record("alice", "New mountain cabin")])
            assert _ids(reader, "mountain") == ["alice"]
            assert restarted.delete_scope(account_id="academy", owner_space="user:bob") == 1
            restarted.delete(["alice"])
            assert reader.health()["records"] == 1
        finally:
            assert restarted.close()
    finally:
        assert reader.close()
        assert writer.close()


def test_sqlite_rebuild_keeps_newer_publications_and_retries(tmp_path):
    path = str(tmp_path / "index.db")
    writer, reader = SQLiteLexicalIndex(path), SQLiteLexicalIndex(path)
    try:
        writer.upsert_many([_record("alice", "original marker")])
        rebuild_id = reader.begin_rebuild()
        writer.mark_scopes_dirty([("academy", "user:alice")])
        writer.upsert_many([_record("alice", "latest marker")])
        reader.replace_scopes(
            rebuild_id=rebuild_id,
            account_id="academy",
            owner_spaces=["user:alice"],
            records=iter([_record("alice", "stale marker")]),
        )
        assert _ids(reader, "latest") == ["alice"]
        assert reader.dirty_generations("academy", ["user:alice"])["user:alice"] > 0

        assert reader.replace_scopes(
            rebuild_id=reader.begin_rebuild(),
            account_id="academy",
            owner_spaces=["user:alice"],
            records=iter([_record("alice", "latest marker")]),
        )
        assert writer.ready_scopes("academy", ["user:alice"]) == {"user:alice"}
        assert _ids(writer, "latest") == ["alice"]
    finally:
        assert writer.close()
        assert reader.close()


@pytest.mark.parametrize("staged_before_cleanup", [0, 1])
def test_scope_cleanup_settles_concurrent_rebuild(tmp_path, monkeypatch, staged_before_cleanup):
    from providers.lexical_index import sqlite_index

    monkeypatch.setattr(sqlite_index, "_REBUILD_BATCH_SIZE", 1)
    path = str(tmp_path / "index.db")
    writer, cleaner = SQLiteLexicalIndex(path), SQLiteLexicalIndex(path)
    paused, resume = Event(), Event()
    samples = []

    def staged_count():
        with closing(sqlite3.connect(path)) as db:
            return db.execute(
                "SELECT count(*) FROM staged_documents WHERE account_id=?", ("academy",)
            ).fetchone()[0]

    def records():
        if staged_before_cleanup:
            yield _record("first", "fixture")
        paused.set()
        assert resume.wait(10)
        yield _record("second", "fixture")
        samples.append(staged_count())

    try:
        writer.upsert_many([_record("live", "fixture")])
        other_rebuild = cleaner.begin_rebuild()
        with ThreadPoolExecutor(max_workers=1) as executor:
            running = executor.submit(writer.replace_scopes, rebuild_id=writer.begin_rebuild(),
                                      account_id="academy", owner_spaces=["user:alice"], records=records())
            try:
                assert paused.wait(10)
                assert staged_count() == staged_before_cleanup
                assert cleaner.delete_scope(account_id="academy") == 1
                samples.append(staged_count())
            finally:
                resume.set()
            assert running.result(timeout=10) is False
        assert max(samples) == 0
        control = _record("control", "fixture", account="control")
        assert cleaner.replace_scopes(rebuild_id=other_rebuild, account_id="control",
                                      owner_spaces=[control.owner_space], records=[control])
        assert cleaner.matches_scope("control", control.owner_space, [control])
    finally:
        writer.close()
        cleaner.close()


def test_migration_verification_rejects_documents_outside_canonical_scopes(tmp_path):
    from providers.unified_config import OgMemConfig
    from service.migration.engine import inventory
    from service.migration.package import PackageError
    from service.migration.rebuild import Rebuilder

    cfg = OgMemConfig(
        vector_db_type="memory",
        retrieval_lexical_provider="sqlite_fts",
        retrieval_lexical_options={"path": str(tmp_path / "index.db")},
    )
    rebuilder = Rebuilder(cfg)
    index = rebuilder.lexical
    try:
        assert index.replace_scopes(rebuild_id=index.begin_rebuild(), account_id="academy",
                                    owner_spaces=["user:orphan"],
                                    records=[_record("orphan", "lostticket", owner="user:orphan")])
        assert _ids(index, "lostticket", owner_space=["user:orphan"]) == ["orphan"]
        with inventory(tmp_path / "empty.sqlite", lambda kind: ()) as inv:
            with pytest.raises(PackageError, match="unexpected record count"):
                rebuilder.verify(inv)
            index.delete(["orphan"])
            rebuilder.verify(inv)
    finally:
        rebuilder.close()


def test_tenant_purge_clears_configured_sqlite_projection(tmp_path):
    from providers.unified_config import OgMemConfig
    from server.memory_service import MemoryService

    path = str(tmp_path / "index.db")
    reader = SQLiteLexicalIndex(path)
    service = MemoryService(OgMemConfig(
        provider="mock", vector_db_type="memory", storage_backend="sql",
        sql_dialect="opengauss", sql_connection_string="dbname=test",
        retrieval_lexical_provider="sqlite_fts", retrieval_lexical_options={"path": path},
    ))
    try:
        for account in ("academy", "other"):
            assert reader.replace_scopes(
                rebuild_id=reader.begin_rebuild(), account_id=account, owner_spaces=["user:alice"],
                records=[_record(account, "alpine", account=account)],
            )
        assert service._purge_tenant_indexes("academy")["lexical"] == 1
        assert reader.health()["records"] == 1
        assert reader.ready_scopes("academy", ["user:alice"]) == set()
        assert [hit.id for hit in reader.search("alpine", 5, {"account_id": "other"})] == ["other"]
    finally:
        reader.close()
        service.shutdown()
