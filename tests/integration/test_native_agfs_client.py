"""Real C ABI integration: AGFS_NATIVE_LIBRARY selects the compiled library."""

import multiprocessing
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

pytestmark = pytest.mark.integration
from pyagfs.exceptions import AGFSHTTPError

from fs.agfs_adapter.client import DEFAULT_WRITE_CHUNK_SIZE, NativeAGFSClient, create_agfs_client
from providers.unified_config import OgMemConfig


def test_native_crud_binary_unicode_and_concurrency(native):
    client, mount, _ = native
    client.mkdir(mount + "/目录")
    path = mount + "/目录/数据"
    payload = "你好".encode() + bytes(range(256))
    client.create(path)
    assert client.stat(path)["size"] == 0
    client.write(path, payload)
    assert client.read(path) == payload
    assert client.read(path, 2, 9) == payload[2:11]
    assert client.stat(path)["size"] == len(payload)
    client.mv(path, path + "-renamed")
    assert client.read(path + "-renamed") == payload
    assert client.ls(mount + "/目录")[0]["name"] == "数据-renamed"

    def roundtrip(i):
        target = mount + "/thread-" + str(i)
        client.write(target, str(i).encode())
        assert client.read(target) == str(i).encode()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(roundtrip, range(32)))
    client.rm(path + "-renamed")
    client.mkdir(mount + "/empty")
    assert client.stat(mount + "/empty")["isDir"]


def test_native_snapshot_releases_gate_before_volume_lock(tmp_path):
    import fcntl
    from threading import Timer

    import yaml

    from service.migration.executor import ExecutorStore
    from service.migration.snapshot import SourceSnapshot
    from service.migration.storage import storage

    library = os.environ.get("AGFS_NATIVE_LIBRARY")
    if not library:
        pytest.skip("compiled Native AGFS client required")
    volume = tmp_path / "local"
    volume.mkdir()
    conf = tmp_path / "agfs.yaml"
    conf.write_text(yaml.safe_dump({"plugins": {"localfs": {
        "enabled": True, "path": "/local", "config": {"local_dir": str(volume)},
    }}}))
    cfg = OgMemConfig(agfs_transport="native", agfs_native_library=library,
                      agfs_native_config=str(conf), agfs_mount_prefix="/local")
    gate = ExecutorStore(tmp_path / "gate.db", "native-budget")
    fd = os.open(volume, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    fallback = Timer(5, fcntl.flock, args=(fd, fcntl.LOCK_UN))
    fallback.start()
    try:
        with pytest.raises(TimeoutError):
            with SourceSnapshot(gate, "export", timeout=2).scope(), storage(cfg) as adapter:
                adapter._ls("/local")
        assert not fallback.finished.is_set() and gate.status() is None
    finally:
        fallback.cancel()
        fallback.join()
        os.close(fd)

    with SourceSnapshot(gate, "retry", timeout=5).scope(), storage(cfg) as adapter:
        assert adapter._ls("/local") == []


def _export_while_native_reader_is_blocked(cfg, workspace, task, ready):
    import time

    from service.migration.executor import ExecutorStore
    from service.migration.snapshot import SourceSnapshot
    from service.migration.storage import storage

    gate = ExecutorStore.for_workspace(workspace)
    with gate.job_execution_lock():
        gate.save_job(dict(id=task, kind='export', status='running', created_at=time.time()))
        with SourceSnapshot(gate, task, timeout=20).scope(), storage(cfg) as adapter:
            ready.send(adapter.client._process.pid)
            adapter._ls(cfg.agfs_mount_prefix)


@pytest.mark.skipif(sys.platform != 'linux', reason='test observes the native reader waiting on a Linux volume lock')
def test_native_export_reader_stops_when_owner_is_killed(native, tmp_path):
    import fcntl
    import multiprocessing
    import signal
    import time
    import uuid
    from pathlib import Path

    from service.migration.executor import ExecutorStore

    _, mount, config = native
    cfg = OgMemConfig(agfs_transport='native', agfs_native_library=os.environ['AGFS_NATIVE_LIBRARY'],
                      agfs_native_config=str(config), agfs_mount_prefix=mount)
    workspace = tmp_path / 'job-state'
    gate = ExecutorStore.for_workspace(workspace)
    descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    ctx = multiprocessing.get_context('spawn')
    receive, send = ctx.Pipe(duplex=False)
    pid = None
    process = ctx.Process(target=_export_while_native_reader_is_blocked,
                          args=(cfg, workspace, str(uuid.uuid4()), send))
    process.start()
    send.close()
    try:
        assert receive.poll(10)
        pid = receive.recv()
        tasks = Path(f'/proc/{pid}/task')
        deadline = time.monotonic() + 5
        while not any('locks_lock_inode_wait' == wchan.read_text().strip() for wchan in tasks.glob('*/wchan')):
            assert time.monotonic() < deadline, 'native reader did not block on the volume'
            time.sleep(.02)
        process.kill()
        process.join(5)
        assert process.exitcode == -signal.SIGKILL
        deadline = time.monotonic() + 5
        while gate.status() is not None:
            gate.retire_interrupted_exports()
            assert time.monotonic() < deadline, 'source writes did not reopen after the native reader stopped'
            time.sleep(.02)
        # init may keep the orphan as a zombie, which already released its locks.
        status = Path(f'/proc/{pid}/status')
        if status.exists():
            assert any(line.startswith('State:\tZ') for line in status.read_text().splitlines())
        pid = None
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
        if pid is not None:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        receive.close()
        os.close(descriptor)


def test_native_stream_writes_binary_empty_and_truncates(native):
    from io import BytesIO

    client, mount, _ = native
    root = mount + "/business"
    client.mkdir(root)
    payload = bytes(range(256)) * 9000

    class BoundedStream(BytesIO):
        def read(self, size=-1):
            assert 0 < size <= DEFAULT_WRITE_CHUNK_SIZE
            return super().read(size)

    client.write_stream(root + "/binary", BoundedStream(payload))
    assert client.read(root + "/binary") == payload
    client.write_stream(root + "/empty", BytesIO(b""))
    assert client.read(root + "/empty") == b""
    client.write_stream(root + "/binary", BytesIO(b"short"))
    assert client.read(root + "/binary") == b"short"
    client.write_stream(root + "/binary", BytesIO(b""))
    assert client.read(root + "/binary") == b""
    assert {entry["name"] for entry in client.ls(root)} == {"binary", "empty"}


def test_native_recovery_source_read_failure_leaves_no_pending_write(native, tmp_path):
    from io import BytesIO
    from functools import partial

    from fs.agfs_adapter.client import write_recovery_file
    from service.migration.executor import ExecutorStore

    class FailingStream(BytesIO):
        def read(self, size):
            if self.tell():
                raise OSError("local backup read failed")
            return super().read(size)

    client, mount, _ = native
    gate = ExecutorStore.for_workspace(tmp_path / "control")
    task = "restore"
    gate.enter(task, mode="import")
    gate.start_import(task, "binding")
    gate.set_outcome(task, "modifying")
    scope = partial(gate.mutation, task, component="agfs-restore")
    with pytest.raises(OSError, match="local backup read failed"):
        write_recovery_file(client, mount + "/partial", FailingStream(b"written"), write_scope=scope)
    gate.wait_drained(task, 0)
    assert client.read(mount + "/partial") == b"written"


@pytest.mark.skipif(sys.platform != "linux", reason="recovery requires Linux localfs identity")
def test_native_recovery_preserves_directory_modes_and_retries_missing_root(native, tmp_path):
    from service.migration.tree_backup import AGFSTreeBackup

    client, mount, _ = native
    root = mount + "/owned"
    child = root + "/private"
    client.mkdir(root, mode="700")
    client.mkdir(child, mode="700")
    client.write(child + "/body", b"saved")
    client.chmod(child, 0o500)
    backup = AGFSTreeBackup(client, [root], lambda: {})
    destination = tmp_path / "recovery"
    client.chmod(child, (1 << 22) | 0o500)  # Go os.ModeSetgid
    from service.migration.package import PackageError
    with pytest.raises(PackageError, match="special permission"):
        backup.capture(tmp_path / "unsupported")
    client.chmod(child, 0o500)
    manifest = backup.capture(destination)

    client.chmod(child, 0o700)
    client.rm(root, recursive=True)
    backup.restore(destination, manifest)
    backup.restore(destination, manifest)
    assert client.read(child + "/body") == b"saved"
    assert client.stat(root)["mode"] & 0o777 == 0o700
    assert client.stat(child)["mode"] & 0o777 == 0o500
    client.chmod(child, 0o700)


@pytest.mark.parametrize("ancestor", [False, True])
@pytest.mark.skipif(sys.platform != "linux", reason="recovery requires Linux localfs identity")
def test_recovery_rejects_symbolic_root_paths(native, tmp_path, ancestor):
    from service.migration.package import PackageError
    from service.migration.tree_backup import AGFSTreeBackup

    client, mount, _ = native
    root = "parent/owned" if ancestor else "owned"
    linked = tmp_path / ("parent" if ancestor else "owned")
    owned = tmp_path / root
    owned.mkdir(parents=True)
    (owned / "original").write_bytes(b"original")
    backup = AGFSTreeBackup(client, [mount + "/" + root], lambda: {"volume": mount})
    destination = tmp_path / "backup"
    manifest = backup.capture(destination)

    moved = tmp_path / "neighbor"
    linked.rename(moved)
    linked.symlink_to(moved, target_is_directory=True)
    with pytest.raises(PackageError, match="symbolic link|file type"):
        backup.capture(tmp_path / "rejected")
    with pytest.raises(PackageError, match="symbolic link|file type"):
        backup.restore(destination, manifest)
    assert linked.is_symlink()
    untouched = moved / "owned" if ancestor else moved
    assert (untouched / "original").read_bytes() == b"original"


def test_native_backup_identity_ignores_inactive_http_endpoint(native, tmp_path):
    from contextlib import ExitStack
    from types import SimpleNamespace
    from service.migration.bundle import backup_components
    from service.migration.package import PackageError

    client, mount, config = native
    client.mkdir(mount + "/accounts")
    cfg = OgMemConfig(
        storage_backend="agfs", agfs_transport="native", agfs_base_url="http://unused-a",
        agfs_mount_prefix=mount, agfs_native_library=os.environ["AGFS_NATIVE_LIBRARY"],
        agfs_native_config=str(config),
    )
    adapter = SimpleNamespace(client=client, prefix=mount, _ls=client.ls)
    with ExitStack() as lifetime:
        backup = backup_components(cfg, SimpleNamespace(records=lambda kind: []), adapter,
                                   SimpleNamespace(vector=None, lexical=None), lifetime)["content"]
        destination = tmp_path / "backup"
        manifest = backup.capture(destination)
        identity = manifest["resource"]
        assert identity["resource"] == {"transport": "native", "prefix": mount}
        cfg.agfs_base_url = "http://unused-b"
        backup.validate(destination, manifest)
        legacy = {**identity, "resource": {"prefix": mount, "endpoint": {"host": "unused-a"}}}
        backup.validate(destination, {**manifest, "resource": legacy})
        for altered in ({**legacy, "endpoint": "agfs-native:///different-library"},
                        {**legacy, "resource": {**legacy["resource"], "prefix": "/different"}}):
            with pytest.raises(PackageError, match="target differs"):
                backup.validate(destination, {**manifest, "resource": altered})


def _claim_files(config, mount, owner, ready, results):
    client = NativeAGFSClient(os.environ["AGFS_NATIVE_LIBRARY"], config)
    claimed = []
    for i in range(12):
        ready.wait(timeout=30)
        path = f"{mount}/claim-{i}"
        try:
            client.create(path)
        except AGFSHTTPError as exc:
            if exc.status_code != 409:
                raise
        else:
            client.write(path, owner.encode())
            claimed.append((path, owner))
    results.put(claimed)


def test_processes_share_one_owner_per_claim(native):
    client, mount, config = native
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Barrier(4)
    results = ctx.Queue()
    workers = [
        ctx.Process(target=_claim_files, args=(config, mount, str(i), ready, results))
        for i in range(4)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(45)
        assert worker.exitcode == 0
    claims = [claim for _ in workers for claim in results.get(timeout=5)]
    assert len(claims) == len(dict(claims)) == 12
    assert all(client.read(path) == owner.encode() for path, owner in claims)


def _publish_revisions(config, path, ready, size):
    client = NativeAGFSClient(os.environ["AGFS_NATIVE_LIBRARY"], config)
    ready.wait(timeout=30)
    for revision in range(100):
        client.write(path, bytes([revision]) * size)


def test_processes_read_complete_revisions(native):
    client, mount, config = native
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Barrier(2)
    path = mount + "/shared-state"
    size = DEFAULT_WRITE_CHUNK_SIZE
    client.write(path, b"A" * size)
    writer = ctx.Process(target=_publish_revisions, args=(config, path, ready, size))
    writer.start()
    ready.wait(timeout=30)
    while writer.is_alive():
        data = client.read(path)
        assert len(data) == size
        assert data == data[:1] * size
    writer.join(30)
    assert writer.exitcode == 0
    assert client.read(path) == bytes([99]) * size


def test_native_session_archive_and_process_reopen(native):
    from core.models import RequestContext, Role
    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
    from session.archive_store import SessionArchiveStore

    client, mount, config = native
    store = SessionArchiveStore(AGFSContextFS(client, mount_prefix=mount))
    ctx = RequestContext("acme", "alice", "agent", "session", "trace", Role.ADMIN)
    result = store.write_archive(
        "session",
        "overview",
        "abstract",
        [{"role": "user", "content": "你好"}],
        ctx,
        archive_id="archive",
    )
    assert result.success
    assert store.read_archive("session", "archive", ctx).overview == "overview"
    code = """from fs.agfs_adapter.client import NativeAGFSClient
from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
from session.archive_store import SessionArchiveStore
from core.models import RequestContext, Role
import sys
client=NativeAGFSClient(sys.argv[1],sys.argv[2])
store=SessionArchiveStore(AGFSContextFS(client,mount_prefix=sys.argv[3]))
ctx=RequestContext('acme','alice','agent','session','trace',Role.ADMIN)
assert store.read_archive('session','archive',ctx).overview == 'overview'
"""
    subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            os.environ["AGFS_NATIVE_LIBRARY"],
            str(config),
            mount,
        ],
        check=True,
    )
    second = NativeAGFSClient(os.environ["AGFS_NATIVE_LIBRARY"], config)
    assert second.ls(mount)


def test_transport_factories(native):
    client, mount, config = native
    cfg = OgMemConfig(
        agfs_transport="native",
        agfs_native_library=os.environ["AGFS_NATIVE_LIBRARY"],
        agfs_native_config=str(config),
    )
    assert create_agfs_client(cfg).ls(mount)
    cfg.agfs_transport = "http"
    http = create_agfs_client(cfg)
    assert http.api_base == cfg.agfs_base_url + "/api/v1"


def test_native_service_health_reports_library(native):
    from server.memory_service import MemoryService

    client, mount, config = native
    cfg = OgMemConfig(
        provider="mock",
        vector_db_type="memory",
        storage_backend="agfs",
        agfs_transport="native",
        agfs_native_library=os.environ["AGFS_NATIVE_LIBRARY"],
        agfs_native_config=str(config),
    )
    health = MemoryService(config=cfg).health()
    assert health["status"] == "ok"
    assert health["agfs"] is True
    assert health["agfs_transport"] == "native"
    assert health["agfs_url"] == client.api_base
