"""Leased file publication and terminal account state on SQL and AGFS."""

import http.client
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import psycopg2
import pytest
import requests
from werkzeug.serving import make_server

from core.models import RequestContext, Role
from fs.sql_adapter.tenant_fence import AccountFenceBusyError
from memorybot import files as file_module
from memorybot.gateway import MemoryGateway
from memorybot.models import ChatInput
from memorybot.runtime import BotWorker
from memorybot.store import BotStore
from tests.integration import test_memorybot_upload_purge as uploads
from tests.integration import test_tenant_isolation_opengauss as database
from tests.integration.test_memorybot_runtime import DeterministicLLM

pytestmark = pytest.mark.integration
isolated_database = database.isolated_database
upload_service = uploads.upload_service


@pytest.fixture
def source_page(monkeypatch):
    body = b'<html><title>Background source</title><p>background source body</p></html>'
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    resolve, connect = socket.getaddrinfo, http.client.HTTPConnection

    def resolve_docs(host, *args, **kwargs):
        if host == 'docs.example':
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.4.4', 80))]
        return resolve(host, *args, **kwargs)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setattr(file_module.socket, 'getaddrinfo', resolve_docs)
        monkeypatch.setattr(file_module.http.client, 'HTTPConnection',
            lambda address, port=None, timeout=30, **kwargs: connect(
                '127.0.0.1' if address == '8.8.4.4' else address,
                server.server_port if address == '8.8.4.4' else port, timeout=timeout, **kwargs))
        try:
            yield SimpleNamespace(url='http://docs.example/source.html', body=body, seen=seen)
        finally:
            server.shutdown()
            thread.join(5)


def worker_task(value, source_page, kind):
    service = value.service
    service.memory._llm = DeterministicLLM()
    ctx = RequestContext(value.account, 'alice', 'memorybot', 'background-session', 'worker', role=Role.ADMIN)
    service.memory.get_tenant_admin_service().create_agent(ctx, value.account, ctx.agent_id, owner_user_id='alice')
    if kind == 'artifact':
        with service.store.transaction(value.account, 'alice') as tx:
            session = tx.insert('bot_session', {'session_id': ctx.session_id, 'agent_id': ctx.agent_id,
                'title': 'background artifact', 'scope': {'memory_scope': 'user', 'resource_ids': []}})
            task_id = 'background-artifact'
            service.store.create_task(tx, {'task_id': task_id, 'kind': 'chat', 'session_id': ctx.session_id,
                'request_id': 'artifact', 'input': ChatInput(text='整理周报', template_id='weekly_report').model_dump(),
                'accepted_authz': service.snapshot(ctx, session=session, task_id=task_id)})
    else:
        response = requests.post(value.url, headers=value.headers,
            json={'source_kind': 'url', 'source_url': source_page.url}, timeout=20)
        assert response.status_code == 202, response.text
        task_id = response.json()['data']['task']['task_id']
    service.store.claim = partial(service.store.claim, account_id=value.account)
    worker = BotWorker(service.store, MemoryGateway(service.memory, lambda task: ctx), service.files, service.config)
    return worker, task_id


def purge_account(value):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            value.purge.request(value.root, value.account)
            return uploads.finish_purge(value)
        except AccountFenceBusyError:
            value.purge_contended.set()
            time.sleep(0.02)
    pytest.fail("purge did not acquire its account fence")


def wait_for_purge(value, future):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if future.done():
            return future.result()["status"]
        if value.purge_contended.wait(0.02):
            return "account_lock_wait"
    pytest.fail("purge did not reach the account fence")


def objects(value, paths):
    remaining = []
    for path in paths:
        try:
            remaining.append({'path': path, 'body': value.service.files.client.read(path).decode()})
        except Exception as exc:
            if not value.service.files._missing_object(exc):
                raise
    return remaining


@pytest.mark.parametrize('pause', ['url_fetch', 'body', 'parsed', 'artifact'])
def test_background_publication_is_settled_by_tenant_purge(upload_service, source_page, monkeypatch, pause):
    value = upload_service
    worker, task_id = worker_task(value, source_page, pause)
    entered, release = threading.Event(), threading.Event()
    paths = []
    fetch, write = value.service.files.fetch, value.service.files.client.write

    def barrier():
        entered.set()
        assert release.wait(30), 'publication barrier timed out'

    def fetching(url):
        result = fetch(url)
        if pause == 'url_fetch':
            barrier()
        return result

    def writing(path, data, *args, **kwargs):
        paths.append(path)
        if ((pause in {'body', 'artifact'} and path.endswith('/content'))
                or (pause == 'parsed' and path.endswith('/parsed.json'))):
            barrier()
        return write(path, data, *args, **kwargs)

    monkeypatch.setattr(value.service.files, 'fetch', fetching)
    monkeypatch.setattr(value.service.files.client, 'write', writing)
    with ThreadPoolExecutor(max_workers=2) as executor:
        running = executor.submit(worker.run_once)
        try:
            assert entered.wait(20), running.result() if running.done() else 'worker barrier'
            deleting = executor.submit(purge_account, value)
            before_release = wait_for_purge(value, deleting)
        finally:
            release.set()
        worker_result = running.result(timeout=25)
        status = deleting.result(timeout=25)
    remaining = objects(value, paths)
    database.report('background-purge', {'task_id': task_id, 'kind': pause,
        'source_get': source_page.seen, 'source_body': source_page.body.decode()},
        before_release=before_release, worker=worker_result, purge=status, remaining=remaining)
    assert status['status'] == 'completed', status
    assert remaining == []


@pytest.mark.parametrize('kind', ['url', 'artifact'])
def test_active_worker_publishes_source_and_artifact(upload_service, source_page, kind):
    value = upload_service
    worker, task_id = worker_task(value, source_page, kind)
    for _ in range(5):
        worker.run_once()
        task = value.service.store.get_task(value.account, task_id)
        if task['state'] == 'succeeded':
            break
    database.report('active-background', {'kind': kind, 'source_get': source_page.seen}, task=task)
    assert task['state'] == 'succeeded', task
    files = value.service.store.list(value.account, 'bot_file', {'task_id': task_id})
    assert files
    for file in files:
        assert value.service.files.read(value.account, file['storage_key'])


def test_file_publication_keeps_single_connection_pool_lease_alive(upload_service, source_page, monkeypatch):
    from dataclasses import replace

    value = upload_service
    value.service.store.close()
    value.service.store = BotStore(database.SCOPED['ogmem_app'], dialect='opengauss', pool_size=1,
        schema_connection_string=database.SCOPED['ogmem_owner'], enforce_db_isolation=True,
        schema_grant_roles=(database.ROLES['ogmem_app'], database.ROLES['ogmem_worker']))
    value.service.config = replace(value.service.config, pool_size=1, lease_seconds=10, renew_seconds=0.1)
    worker, task_id = worker_task(value, source_page, 'url')
    entered, release = threading.Event(), threading.Event()
    fetch = value.service.files.fetch

    def fetching(url):
        result = fetch(url)
        entered.set()
        assert release.wait(30)
        return result

    def lease():
        with psycopg2.connect(database.SCOPED['ogmem_app']) as conn, conn.cursor() as cur:
            cur.execute('SET LOCAL app.account_id=%s', (value.account,))
            cur.execute('SELECT lease_until FROM bot_task WHERE account_id=%s AND task_id=%s',
                (value.account, task_id))
            return cur.fetchone()[0]

    monkeypatch.setattr(value.service.files, 'fetch', fetching)
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(worker.run_once)
        try:
            assert entered.wait(10)
            initial = lease()
            started = time.monotonic()
            duration = value.service.config.lease_seconds + 0.1
            deadline = started + duration + 10
            latest = initial
            while (time.monotonic() - started < duration
                    or (latest - initial).total_seconds() < duration) and time.monotonic() < deadline:
                time.sleep(0.05)
                latest = lease()
            elapsed = time.monotonic() - started
            assert elapsed >= duration and (latest - initial).total_seconds() >= duration
        finally:
            release.set()
        running.result(timeout=20)
    task = value.service.store.get_task(value.account, task_id)
    database.report('single-pool-publication', {'pool_size': 1, 'lease_seconds': 10},
        initial=initial, renewed=latest, elapsed=elapsed, task=task)
    assert task['state'] == 'succeeded' and task['attempt'] == 1


def test_tenant_purge_settles_worker_waiting_to_retry(upload_service, source_page, monkeypatch):
    value = upload_service
    worker, task_id = worker_task(value, source_page, 'url')
    entered, release = threading.Event(), threading.Event()
    fetch, retry = value.service.files.fetch, value.service.store.retry

    def fetching(url):
        fetch(url)
        raise RuntimeError('source transport interrupted')

    def retrying(*args, **kwargs):
        entered.set()
        assert release.wait(20)
        return retry(*args, **kwargs)

    monkeypatch.setattr(value.service.files, 'fetch', fetching)
    monkeypatch.setattr(value.service.store, 'retry', retrying)
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(worker.run_once)
        try:
            assert entered.wait(15)
            status = purge_account(value)
        finally:
            release.set()
        settled = running.result(timeout=20)
    database.report('purge-worker-retry', {'task_id': task_id, 'source_get': source_page.seen},
        purge=status, worker=settled)
    assert status['status'] == 'completed' and settled is True


def test_deleted_account_is_terminal_for_freeze_and_repeat_purge(upload_service, monkeypatch):
    import importlib

    value = upload_service
    module = importlib.import_module('server.app')
    monkeypatch.setattr(module, '_service', value.service.memory)
    monkeypatch.setattr(value.service.memory, '_tenant_purge_service', value.purge)
    server = make_server('127.0.0.1', 0, module.app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f'http://127.0.0.1:{server.server_port}/api/v1/admin/accounts/{value.account}'
    headers = {'X-API-Key': 'test-root'}
    try:
        first = requests.delete(url, headers=headers, timeout=20)
        assert first.status_code == 202, first.text
        value.purge.run_once(value.account)
        completed = requests.get(url + '/purge', headers=headers, timeout=20)
        frozen = requests.post(url + '/suspend', headers=headers, timeout=20)
        repeated = requests.delete(url, headers=headers, timeout=20)
        account = requests.get(url, headers=headers, timeout=20)
        database.report('deleted-account-terminal', {'requests': ['DELETE ' + url,
            'POST ' + url + '/suspend', 'DELETE ' + url]},
            completed=completed.json(), freeze={'status': frozen.status_code, 'body': frozen.json()},
            repeated={'status': repeated.status_code, 'body': repeated.json()}, account=account.json())
        assert completed.json()['status'] == repeated.json()['status'] == 'completed'
        assert completed.json()['job_id'] == repeated.json()['job_id']
        assert account.json()['status'] == 'deleted'
        assert frozen.status_code == 400
    finally:
        server.shutdown()
        thread.join(5)
