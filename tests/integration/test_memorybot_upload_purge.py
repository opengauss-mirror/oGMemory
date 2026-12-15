"""Multipart publication and tenant deletion against shared SQL and AGFS."""

import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
import requests
from flask import Flask
from werkzeug.serving import make_server

from core.models import RequestContext, Role
from core.tenant_scope import account_fence_key
from fs.sql_adapter.tenant_fence import AccountFenceBusyError
from memorybot.config import BotConfig
from memorybot.http import create_blueprint
from memorybot.models import UPLOAD_OPERATION
from memorybot.worker import create_service
from server.memory_service import MemoryService
from server.tenant_purge import TenantPurgeService
from tests.integration import test_tenant_isolation_opengauss as database
from tests.unit.server.test_extraction_batch_recovery import NoModel

pytestmark = pytest.mark.integration
isolated_database = database.isolated_database


@pytest.fixture
def upload_service(tmp_path, monkeypatch):
    agfs = os.environ.get("TEST_TENANT_AGFS_URL")
    if not agfs:
        pytest.skip("TEST_TENANT_AGFS_URL selects isolated shared-file storage")
    app_pool, worker_pool = database.make_pool(), database.make_pool("ogmem_worker")
    memory = MemoryService(database.memory_config())
    memory._llm = NoModel()
    memory._sql_pool, memory._sql_worker_pool = app_pool, worker_pool
    account = "upload-purge-" + uuid4().hex
    key = memory.get_key_manager().create_account(account, "alice")
    mount = "/local/" + account
    config_file = tmp_path / "bot.yaml"
    config_file.write_text(json.dumps({"bot": {"files": {"base_url": agfs, "mount_prefix": mount}}}))
    monkeypatch.setenv("OGMEM_CONFIG", str(config_file))
    service = create_service(memory, BotConfig(enabled=True,
        connection_string=database.SCOPED["ogmem_app"], files_base_url=agfs, files_mount_prefix=mount))
    service.files.client.mkdir(mount)
    app = Flask(__name__)
    app.register_blueprint(create_blueprint(lambda: service))
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    purge = TenantPurgeService(worker_pool, memory.get_key_manager(), memory.get_audit_service(),
        cleanup_external=memory._purge_tenant_external,
        cleanup_indexes=memory._purge_tenant_indexes, cleanup_cache=memory._purge_tenant_cache)
    value = SimpleNamespace(service=service, account=account, purge=purge,
        root=RequestContext(account, "root", "", "", "purge", role=Role.ROOT),
        url=f"http://127.0.0.1:{server.server_port}/api/v1/bot/files",
        headers={"X-API-Key": key, "Idempotency-Key": "upload-race"}, purge_contended=threading.Event())
    try:
        yield value
    finally:
        server.shutdown()
        thread.join(5)
        service.files.delete_account_objects(account)
        service.store.close()
        memory.shutdown()


def finish_purge(value):
    deadline = time.monotonic() + 15
    while True:
        value.purge.run_once(value.account)
        status = value.purge.status(value.root, value.account)
        if status["status"] in {"completed", "failed"}:
            return status
        if time.monotonic() >= deadline:
            pytest.fail(f"tenant purge did not finish: {status}")
        time.sleep(0.02)


def test_active_tenant_upload_and_idempotent_replay(upload_service):
    value = upload_service
    responses = [requests.post(value.url, headers=value.headers,
        files={"file": ("source.txt", b"active source body", "text/plain")}, timeout=20)
        for _ in range(2)]
    database.report("active-multipart", {"method": "POST", "path": "/api/v1/bot/files", "replays": 2},
        responses=[{"status": response.status_code, "body": response.json()} for response in responses])
    assert [response.status_code for response in responses] == [202, 202]
    first, second = [response.json()["data"] for response in responses]
    assert first == second
    stored = value.service.store.get(value.account, "bot_file", {"file_id": first["file"]["file_id"]})
    assert value.service.files.read(value.account, stored["storage_key"]) == b"active source body"
    assert first["file"]["sha256"] == hashlib.sha256(b"active source body").hexdigest()


@pytest.mark.parametrize("pause", ["reservation", "write"])
def test_tenant_purge_settles_inflight_multipart_publication(upload_service, monkeypatch, pause):
    value = upload_service
    entered, release = threading.Event(), threading.Event()
    writes = []
    original_write = value.service.files.client.write

    def write(path, data, *args, **kwargs):
        if path.endswith("/content"):
            writes.append(path)
            if pause == "write":
                entered.set()
                assert release.wait(20), "publication barrier timed out"
        return original_write(path, data, *args, **kwargs)

    monkeypatch.setattr(value.service.files.client, "write", write)
    original_transaction = value.service.store.transaction

    @contextmanager
    def transaction(*args, **kwargs):
        with original_transaction(*args, **kwargs) as tx:
            yield tx
            pending = (threading.current_thread() is not threading.main_thread()
                and tx.get("bot_request", {"operation": UPLOAD_OPERATION}) is not None)
        if pause == "reservation" and pending and not entered.is_set():
            entered.set()
            assert release.wait(20), "reservation barrier timed out"

    if pause == "reservation":
        monkeypatch.setattr(value.service.store, "transaction", transaction)

    def upload():
        return requests.post(value.url, headers=value.headers,
            files={"file": ("source.txt", b"concurrent source body", "text/plain")}, timeout=30)

    def purge():
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                value.purge.request(value.root, value.account)
                return finish_purge(value)
            except AccountFenceBusyError:
                value.purge_contended.set()
                time.sleep(0.02)
        pytest.fail("purge did not acquire its account fence")

    with ThreadPoolExecutor(max_workers=2) as executor:
        uploading = executor.submit(upload)
        try:
            assert entered.wait(15), uploading.result() if uploading.done() else "upload barrier"
            deleting = executor.submit(purge)
            deadline = time.monotonic() + 10
            while not deleting.done() and time.monotonic() < deadline:
                if value.purge_contended.wait(0.02):
                    break
            assert deleting.done() or value.purge_contended.is_set()
        finally:
            release.set()
        response = uploading.result(timeout=20)
        status = deleting.result(timeout=20)
    remaining = []
    for path in writes:
        try:
            remaining.append({"path": path, "body": value.service.files.client.read(path).decode()})
        except Exception as exc:
            if not value.service.files._missing_object(exc):
                raise
    database.report("multipart-purge-race", {"method": "POST", "path": "/api/v1/bot/files",
        "filename": "source.txt", "body": "concurrent source body", "pause": pause},
        http_status=response.status_code, http_body=response.json(),
        purge=status, remaining=remaining)
    assert status["status"] == "completed", status
    assert remaining == []


def test_session_creation_holds_account_fence(upload_service, monkeypatch):
    value = upload_service
    admin = RequestContext(value.account, "alice", "memorybot", "", "session-fence", role=Role.ADMIN)
    value.service.memory.get_tenant_admin_service().create_agent(
        admin, value.account, admin.agent_id, owner_user_id=admin.user_id
    )
    create_session = value.service.create_session
    modes = []

    def observe(ctx, tx, data):
        result = create_session(ctx, tx, data)
        key = account_fence_key(ctx.account_id) & ((1 << 64) - 1)
        tx.cursor.execute(
            "SELECT mode FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory' "
            "AND classid=%s AND objid=%s AND objsubid=1 AND granted",
            (key >> 32, key & 0xFFFFFFFF),
        )
        modes.extend(row["mode"] for row in tx.cursor.fetchall())
        return result

    monkeypatch.setattr(value.service, "create_session", observe)
    path = "/api/v1/bot/sessions"
    body = {"title": "Session fence"}
    response = requests.post(value.url.removesuffix("/files") + "/sessions", headers=value.headers,
                             json=body, timeout=15)
    database.report("session-transaction-fence", {"method": "POST", "path": path, "body": body},
                    http_status=response.status_code, http_body=response.json(), account_locks=modes)
    assert response.status_code == 201, response.text
    assert modes == ["ShareLock"]
