import json
import os
from contextlib import closing
from pathlib import PurePosixPath
from time import monotonic, sleep
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import make_dsn, parse_dsn
from psycopg2.extras import Json

from core.models import RequestContext, Role
from memorybot.config import BotConfig
from memorybot.files import AGFSFileStore
from memorybot.models import UPLOAD_OPERATION
from memorybot.store import BotStore
from providers.unified_config import OgMemConfig
from server.service_factory import close_service, create_service
from tests.integration.test_tenant_isolation_opengauss import purge_database as purge_database

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("deployment", ["configured-files", "pure-sql", "recorded-files", "libpq-user", "libpq-worker"])
def test_purge_resumes_after_restart_and_cleans_tenant_data(monkeypatch, tmp_path, deployment, purge_database, request):
    import server.app as module

    account = "purge-" + uuid4().hex[:12]
    other = "keep-" + uuid4().hex[:12]
    cfgfile = tmp_path / "bot.yaml"
    with_files = deployment in {"configured-files", "recorded-files"}
    monkeypatch.setenv("OGMEM_CONFIG", str(cfgfile))
    settings = {}
    if with_files:
        address = os.environ.get("MEMORYBOT_TEST_AGFS_URL")
        if not address:
            pytest.skip("MEMORYBOT_TEST_AGFS_URL is required")
        mount = "/memorybot/lifecycle-" + uuid4().hex
        settings = {"bot": {"enabled": False, "files": {"base_url": address, "mount_prefix": mount}}}
        files = AGFSFileStore(address, mount)
        files.client.mkdir(mount)
        request.addfinalizer(lambda: files.client.rm(mount, recursive=True))
        revisions = [files.publish(account, "file", data) for data in (b"first", b"second")]
        for revision in revisions:
            files.write_parsed(account, revision["storage_key"], {"text": "indexed"})
        keep = files.publish(other, "file", b"retained")
    if deployment == "recorded-files":
        monkeypatch.setattr(BotConfig, "files_base_url", address)
        monkeypatch.setattr(BotConfig, "files_mount_prefix", mount)
    cfgfile.write_text(json.dumps(settings))
    dsns = purge_database
    app, owner, worker = dsns["app"], dsns["owner"], dsns["worker"]
    if deployment == "libpq-user":
        runtime = parse_dsn(owner)
        monkeypatch.setenv("PGUSER", runtime.pop("user"))
        app, owner, worker = make_dsn(**runtime), None, None
    elif deployment == "libpq-worker":
        runtime = parse_dsn(worker)
        monkeypatch.setenv("PGUSER", runtime.pop("user"))
        worker = make_dsn(**runtime)
    cfg = OgMemConfig(provider="mock", storage_backend="sql", sql_dialect="opengauss",
        sql_connection_string=app, sql_schema_connection_string=owner,
        sql_worker_connection_string=worker, deployment_mode="production",
        role_control_enabled=True, root_api_key="root-secret",
        tenancy_enforce_db_isolation=deployment not in {"libpq-user", "libpq-worker"},
        vector_db_type="memory", opengauss_dimension=3,
        migration_workspace=str(tmp_path / "migration"))
    headers = {"X-API-Key": "root-secret"}
    url = f"/api/v1/admin/accounts/{account}"
    if deployment == "recorded-files":
        bot_config = BotConfig.load(ogmem=cfg)
        assert bot_config.enabled is False
        assert (bot_config.files_base_url, bot_config.files_mount_prefix) == (
            BotConfig.files_base_url, BotConfig.files_mount_prefix,
        ) == (address, mount)
    service = create_service(cfg)
    try:
        monkeypatch.setattr(module, "_service", service)
        service.get_key_manager().create_account(account, "alice")
        service.get_key_manager().create_account(other, "alice")
        with closing(psycopg2.connect(dsns["owner"])) as conn, conn, conn.cursor() as cur:
            cur.execute("CREATE TABLE other_application_orders (account_id text, order_name text)")
            cur.execute("INSERT INTO other_application_orders VALUES (%s,%s)", (account,"foreign order"))
            cur.execute(sql.SQL("GRANT SELECT, DELETE ON other_application_orders TO {}").format(
                sql.Identifier(parse_dsn(dsns["worker"])["user"]),
            ))
        if deployment == "recorded-files":
            bot = BotStore(pool=service._get_shared_sql_pool())
            with bot.transaction(account, "alice") as tx:
                tx.cursor.execute("INSERT INTO bot_request (account_id,user_id,operation,request_id,request_hash,"
                                  "response_status,response_body) VALUES (%s,%s,%s,%s,%s,202,%s)",
                                  (account, "alice", UPLOAD_OPERATION, "file", revisions[0]["sha256"],
                                   Json({"file": revisions[0]})))
        assert service.get_tenant_purge_service().close()
        with module.app.test_client() as client:
            response = client.delete(url, headers=headers)
            assert response.status_code == 202, response.get_json()
            job = response.get_json()
            assert job["status"] == "queued"
    finally:
        close_service(service)

    restarted = create_service(cfg)
    try:
        purge = restarted._tenant_purge_service
        assert purge is not None
        deadline = monotonic() + 20
        ctx = RequestContext(account, "root", "", "request", str(uuid4()), role=Role.ROOT)
        status = purge.status(ctx, account)
        while monotonic() < deadline:
            status = purge.status(ctx, account)
            if status["status"] in {"completed", "failed"}:
                break
            sleep(0.25)
        assert status["status"] == "completed", status
        monkeypatch.setattr(module, "_service", restarted)
        with module.app.test_client() as client:
            response = client.get(url + "/purge", headers=headers)
            assert response.status_code == 200
            status = response.get_json()
        assert status["job_id"] == job["job_id"]
        assert status["receipt"]["external"]["result"]["bot_files"] == {"files": int(with_files)}
        assert status["receipt"]["audit"]["result"]["account_status"] == "deleted"
        with closing(psycopg2.connect(dsns["owner"])) as conn, conn.cursor() as cur:
            cur.execute("SELECT order_name FROM other_application_orders WHERE account_id=%s", (account,))
            assert cur.fetchone() == ("foreign order",)
        if with_files:
            for revision in revisions:
                folder = str(PurePosixPath(files._path(account, revision["storage_key"])).parent)
                assert files.client.ls(folder) == []
            assert files.read(other, keep["storage_key"]) == b"retained"
    finally:
        close_service(restarted)
