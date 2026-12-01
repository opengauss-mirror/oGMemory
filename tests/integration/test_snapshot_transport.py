"""Real network deadlines and export recovery across processes."""
import time
import uuid

import pytest
from service.migration.executor import ExecutorStore as MaintenanceStore
from service.migration.snapshot import SourceSnapshot
from tests.unit.service.migration.test_export_jobs import queue, wait

pytestmark = pytest.mark.integration


def test_sql_snapshot_stalled_handshake_is_bounded(tmp_path):
    import socket
    import threading
    import time

    from providers.unified_config import OgMemConfig
    from service.migration.sql_snapshot import SnapshotConnection

    stop = threading.Event()
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    listener.settimeout(2)
    def stalled_server():
        with listener:
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                return
            with conn:
                stop.wait(2)
    thread = threading.Thread(target=stalled_server)
    thread.start()
    gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    cfg = OgMemConfig(storage_backend='sql', sql_connection_string=(
        f'host=127.0.0.1 port={listener.getsockname()[1]} dbname=ignored user=ignored'))
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError), SourceSnapshot(gate, 'snapshot', timeout=.15).scope():
            SnapshotConnection(cfg.sql_connection_string, started + .15)
        assert time.monotonic() - started < 1
        assert gate.status() is None
    finally:
        stop.set()
        thread.join(3)


def test_snapshot_bounds_real_http_read_wait(tmp_path):
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from types import SimpleNamespace

    from service.migration.storage import storage

    receiving = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            receiving.set()
            self.send_response(200)
            self.send_header("Content-Length", "82")
            self.end_headers()
            try:
                self.wfile.write(b"{")
                for _ in range(80):
                    if release.wait(.05):
                        break
                    self.wfile.write(b" ")
                self.wfile.write(b"}")
            except BrokenPipeError:
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    gate = MaintenanceStore(tmp_path / "gate.db", "http-budget")
    cfg = SimpleNamespace(storage_backend="agfs", agfs_transport="http", agfs_mount_prefix="/local",
                          agfs_base_url=f"http://127.0.0.1:{server.server_port}")
    try:
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            with SourceSnapshot(gate, "export", timeout=2).scope(), storage(cfg) as adapter:
                adapter.check()
        assert time.monotonic() - start < 3
        assert receiving.is_set() and not release.is_set()
        assert gate.status() is None
    finally:
        release.set()
        server.shutdown()
        thread.join(2)
        server.server_close()



@pytest.mark.parametrize('watching', [True, False])
def test_export_process_exit_resumes_writes_without_status_poll(queue, watching):
    import subprocess
    import sys
    from service.migration.executor import ServiceParticipant

    identity = str(uuid.uuid4())
    code = '''
import os,sys,time
from pathlib import Path
from types import SimpleNamespace
from service.migration.jobs import InstanceJobs
from service.migration.executor import ExecutorStore as MaintenanceStore
from service.migration.file_lock import exclusive_file
from service.migration.snapshot import SourceSnapshot
root, identity = Path(sys.argv[1]), sys.argv[2]
gate = MaintenanceStore(root / 'gate.db', 'test')
queue = InstanceJobs(SimpleNamespace(workspace=root,gate=gate))
with exclusive_file(queue.root / 'execution.lock'):
 queue.gate.save_job(dict(id=identity,kind='export',status='running',created_at=time.time()))
 artifact = queue.root / f'export-{identity}.tar.gz'
 artifact.write_text('uncommitted export')
 (queue.root / f'.{artifact.name}-partial').mkdir()
 with SourceSnapshot(gate,identity).scope():
  os._exit(17)
'''
    participant = ServiceParticipant(queue.gate, pause=lambda: True, refresh=lambda: True, resume=lambda: True)
    try:
        if watching:
            participant.start_service()
        result = subprocess.run([sys.executable, '-c', code, str(queue.migration.workspace), identity], timeout=15)
        assert result.returncode == 17
        if not watching:
            assert queue.gate.status()['mode'] == 'export'
            participant.start_service()
            assert queue.gate.status() is None
        assert wait(queue, identity)['phase'] == 'interrupted'
        with participant.admission.content_scope():
            assert queue.gate.status() is None
        artifact = queue.root / f'export-{identity}.tar.gz'
        deadline = time.monotonic() + 2
        while artifact.exists() or list(queue.root.glob(f'.{artifact.name}-*')):
            assert time.monotonic() < deadline
            time.sleep(.01)
    finally:
        participant.close()


@pytest.mark.parametrize('partial_cleanup', [False, True])
def test_interrupted_cleanup_resumes_after_recovery_process_exits(queue, partial_cleanup):
    import subprocess
    import sys

    task = str(uuid.uuid4())
    gate = queue.gate
    gate.save_job(dict(id=task, kind='export', status='running', phase='exporting', created_at=time.time()))
    gate.enter(task, mode='export')
    archive = gate.export_path(task)
    archive.write_bytes(b'interrupted export')
    staging = archive.parent / f'.{archive.name}-partial'
    staging.mkdir()

    code = '''
import os
import sys

from service.migration import executor

def interrupt_cleanup(destination):
    if sys.argv[3] == 'partial':
        destination.unlink()
    os._exit(17)

executor.discard_export_artifacts = interrupt_cleanup
executor.ExecutorStore(sys.argv[1], sys.argv[2]).repair_interrupted_exports()
'''
    result = subprocess.run(
        [sys.executable, '-c', code, str(gate.path), 'test', 'partial' if partial_cleanup else 'before'],
        timeout=15,
    )
    assert result.returncode == 17
    assert gate.status() is None
    assert gate.get_job(task)['phase'] == 'interrupted'
    assert archive.exists() is not partial_cleanup
    assert staging.is_dir()

    restarted = MaintenanceStore(gate.path, 'test')
    restarted.repair_interrupted_exports()
    assert not archive.exists()
    assert not staging.exists()
    assert restarted.get_job(task)['status'] == 'failed'


def test_slow_cleanup_does_not_delay_automatic_recovery_of_another_export(queue, monkeypatch):
    import subprocess
    import sys
    from threading import Event

    from service.migration.executor import ServiceParticipant

    gate = queue.gate
    previous, current = str(uuid.uuid4()), str(uuid.uuid4())
    gate.save_job(dict(id=previous, kind='export', status='failed', phase='interrupted'))
    cleaning, finish = Event(), Event()

    def hold_old_cleanup(destination):
        if destination == gate.export_path(previous):
            cleaning.set()
            assert finish.wait(15)

    monkeypatch.setattr('service.migration.executor.discard_export_artifacts', hold_old_cleanup)
    participant = ServiceParticipant(gate, pause=lambda: True, refresh=lambda: True, resume=lambda: True, interval=.02)
    code = '''
import os
import sys
from service.migration.executor import ExecutorStore
from service.migration.snapshot import SourceSnapshot

gate = ExecutorStore(sys.argv[1], 'test')
task = sys.argv[2]
with gate.job_execution_lock():
    gate.save_job(dict(id=task, kind='export', status='running'))
    with SourceSnapshot(gate, task).scope():
        os._exit(17)
'''
    participant.start_service()
    try:
        assert cleaning.wait(3)
        process = subprocess.run([sys.executable, '-c', code, str(gate.path), current], timeout=10)
        assert process.returncode == 17
        # Read the receipt directly so the request path cannot reopen the gate.
        assert wait(queue, current)['phase'] == 'interrupted'
        with participant.admission.content_scope():
            assert gate.status() is None
        assert not finish.is_set()
    finally:
        finish.set()
        participant.close()
        cleaner = getattr(participant, '_export_cleaner', None)
        if cleaner is not None:
            cleaner.join(3)
