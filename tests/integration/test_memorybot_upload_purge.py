"""Multipart publication and tenant deletion against shared SQL and AGFS."""

import hashlib
import json
import os
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
import requests
from flask import Flask
from werkzeug.serving import make_server

from core.models import RequestContext, Role
from memorybot.config import BotConfig
from memorybot.http import create_blueprint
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
