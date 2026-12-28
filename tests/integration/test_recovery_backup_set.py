import json
import os
import uuid

import pytest

from service.migration.backup_set import BackupSet
from service.migration.maintenance import MaintenanceError, MaintenanceStore
from service.migration.package import PackageError
from service.migration.sql_backup import SQLBackup
from service.migration.tree_backup import AGFSTreeBackup


@pytest.fixture
def recovery_targets():
    dsn = os.environ.get("MIGRATION_TEST_ADMIN_DSN")
    url = os.environ.get("MIGRATION_TEST_AGFS_URL")
    if not (dsn and url):
        pytest.skip("isolated AGFS and SQL test services required")
    from pyagfs import AGFSClient

    import psycopg2
    from psycopg2 import sql
    client = AGFSClient(api_base_url=url)
    name = "rec_" + uuid.uuid4().hex
    root = "/local/" + name
    client.mkdir(root)
    conn = None
    try:
        conn = psycopg2.connect(dsn)
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(name)))
            cur.execute("CREATE TABLE memories (id BIGSERIAL PRIMARY KEY, body TEXT NOT NULL)")
            cur.execute("INSERT INTO memories(body) VALUES('original')")
        conn.commit()
        live = root + "/memories"
        client.mkdir(live)
        client.write(live + "/body", b"original\x00")
        client.write(root + "/neighbor", b"untouched")
        yield client, live, conn, name
    finally:
        try:
            if conn is not None:
                try:
                    conn.rollback()
                    with conn.cursor() as cur:
                        cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(name)))
                    conn.commit()
                finally:
                    conn.close()
        finally:
            client.rm(root, recursive=True)


@pytest.fixture
def agfs_target():
    url = os.environ.get("MIGRATION_TEST_AGFS_URL")
    if not url:
        pytest.skip("isolated AGFS test service required")
    from pyagfs import AGFSClient
    client = AGFSClient(api_base_url=url)
    root = "/local/rec_" + uuid.uuid4().hex
    client.mkdir(root)
    try:
        yield client, root
    finally:
        client.rm(root, recursive=True)


@pytest.mark.integration
@pytest.mark.skipif(os.name == "nt", reason="requires durable directory publication")
def test_real_sql_and_agfs_recovery_preserves_target_gate(tmp_path, recovery_targets, monkeypatch):

    client, live, conn, schema = recovery_targets
    gate = MaintenanceStore.for_workspace(tmp_path / "workspace")
    agfs = AGFSTreeBackup(client, [live], lambda: {"root": live})
    components = {
        "sql": SQLBackup(conn, schema, ["memories"]),
        "agfs": agfs,
    }
    backup_dir = tmp_path / "backup"
    backup = BackupSet(gate, "restore", backup_dir, components)

    def assert_target(body, payload):
        with conn.cursor() as cur:
            cur.execute("SELECT body FROM memories")
            assert cur.fetchone() == (body,)
        conn.rollback()
        assert client.read(live + "/body") == payload
        assert gate.status()["id"] == "restore"

    with pytest.raises(MaintenanceError, match="active target"):
        backup.capture()
    with gate.execution_lock():
        gate.enter("restore", mode="import")
        backup.capture()
        client.write(live + "/body", b"changed")
        with conn.cursor() as cur:
            cur.execute("UPDATE memories SET body='changed'")
        conn.commit()

        with monkeypatch.context() as unavailable:
            def reject_probe():
                raise PermissionError("AGFS parent is read-only")
            unavailable.setattr(agfs, "probe_restore", reject_probe)
            with pytest.raises(PermissionError, match="read-only"):
                backup.restore()
        assert_target("changed", b"changed")

        manifest_path = backup.directory / "manifest.json"
        original_manifest = manifest_path.read_bytes()
        edited = json.loads(original_manifest)
        edited["components"]["sql"]["sequences"][0]["called"] = False
        manifest_path.write_text(json.dumps(edited), encoding="utf-8")
        # Reopen the coordinator as a separate recovery invocation would.
        reopened = MaintenanceStore.for_workspace(tmp_path / "workspace")
        recovery = BackupSet(reopened, "restore", backup_dir,
                             {"agfs": agfs, "sql": components["sql"]})
        with pytest.raises(PackageError, match="manifest checksum"):
            recovery.restore()
        assert_target("changed", b"changed")
        with conn.cursor() as cur:
            cur.execute("SELECT is_called FROM memories_id_seq")
            assert cur.fetchone() == (True,)
        conn.rollback()
        manifest_path.write_bytes(original_manifest)

        blob = next(path for path in (backup.directory / "agfs").iterdir()
                    if path.name != "inventory.sqlite")
        original = blob.read_bytes()
        blob.write_bytes(b"corrupt")
        with pytest.raises(PackageError, match="checksum"):
            backup.restore()
        assert_target("changed", b"changed")
        with pytest.raises(MaintenanceError, match="not finished refreshing"):
            gate.reopen("restore")

        blob.write_bytes(original)
        from service.migration import tree_backup
        put = tree_backup.write_recovery_file

        def stop_on_restore(client, path, data, **kwargs):
            if path == live + "/body":
                raise OSError("AGFS restore interrupted")
            return put(client, path, data, **kwargs)

        with monkeypatch.context() as interrupted:
            interrupted.setattr(tree_backup, "write_recovery_file", stop_on_restore)
            with pytest.raises(OSError, match="restore interrupted"):
                backup.restore()
        assert gate.status()["id"] == "restore"
        with pytest.raises(MaintenanceError, match="not finished refreshing"):
            gate.reopen("restore")
        backup.restore()
        assert_target("original", b"original\x00")
        assert client.read(live.rsplit("/", 1)[0] + "/neighbor") == b"untouched"
        gate.request_refresh("restore")
        gate.reopen("restore")


@pytest.mark.integration
def test_http_agfs_recovery_file_limit(tmp_path, agfs_target):
    client, root = agfs_target
    live = root + "/memories"
    client.mkdir(live)
    backup = AGFSTreeBackup(client, [live], lambda: {"root": live})
    path = live + "/large"
    data = b"\x00\xff" * (4 * 1024 * 1024)
    client.write(path, data + b"x")
    with pytest.raises(PackageError, match="HTTP recovery file exceeds"):
        backup.capture(tmp_path / "rejected")
    assert client.read(path, offset=len(data), size=1) == b"x"

    client.write(path, data)
    destination = tmp_path / "backup"
    manifest = backup.capture(destination)
    client.write(path, b"changed")
    backup.restore(destination, manifest)
    assert client.read(path) == data


@pytest.mark.parametrize("failure", ["reject_delete", "reject_put", "lost_delete_response", "lost_put_response"])
def test_agfs_restore_retry_requires_settled_request(tmp_path, agfs_target, monkeypatch, failure):
    import requests
    from pyagfs.exceptions import AGFSClientError
    from fs.agfs_adapter.client import confirmed_rejection
    from service.migration.executor import ExecutorStore

    client, root = agfs_target
    live = root + "/owned"
    client.mkdir(live)
    client.write(live + "/body", b"original")
    gate = ExecutorStore.for_workspace(tmp_path / "control")
    task = "restore"
    scope = lambda operation: gate.mutation(task, component=f"agfs-restore:{operation}", settled=confirmed_rejection)
    component = AGFSTreeBackup(client, [live], lambda: {}, recovery_write_scope=scope)
    point = BackupSet(gate, task, tmp_path / "point", {"agfs": component})
    gate.enter(task, mode="import")
    gate.start_import(task, "test")
    point.capture()
    gate.set_outcome(task, "modifying")
    client.write(live + "/body", b"changed")
    request = client.session.request
    attempts = []
    def response(method, url, **kwargs):
        path = (kwargs.get("params") or {}).get("path")
        target = ("DELETE", live) if "delete" in failure else ("PUT", live + "/body")
        if (method.upper(), path) != target:
            return request(method, url, **kwargs)
        attempts.append(path)
        if failure.startswith("lost_"):
            request(method, url, **kwargs).raise_for_status()
            raise requests.ReadTimeout("response lost after AGFS wrote the file")
        denied = requests.Response()
        denied.status_code = 403
        denied._content = b'{"error":"denied"}'
        denied._content_consumed = True
        return denied

    error = {"reject_delete": AGFSClientError, "reject_put": requests.HTTPError,
             "lost_put_response": requests.ReadTimeout, "lost_delete_response": AGFSClientError}[failure]
    with monkeypatch.context() as patch:
        patch.setattr(client.session, "request", response)
        with pytest.raises(error):
            point.restore()
    assert len(attempts) == 1
    if failure.startswith("lost_"):
        label = "AGFS restore delete" if failure == "lost_delete_response" else "AGFS restore file write"
        with pytest.raises(TimeoutError, match=label):
            point.restore(timeout=.05)
        assert gate.status(task)["phase"] == "drain"
    else:
        point.restore(timeout=1)
    if failure != "lost_delete_response":
        assert client.read(live + "/body") == b"original"
