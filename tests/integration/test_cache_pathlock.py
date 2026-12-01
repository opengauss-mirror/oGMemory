"""Real Redis + AGFS HTTP/native pathlock acceptance (Linux).

Set OGMEM_TEST_AGFS_BINARY, AGFS_NATIVE_LIBRARY and OGMEM_TEST_REDIS_SERVER.
Every Redis instance and data directory belongs only to this test module.
"""

import multiprocessing
import os
import subprocess
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
import yaml

from core.models import RequestContext
from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
from fs.agfs_adapter.client import create_agfs_client


def _wait(check, process, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"test service exited: {process.returncode}")
        try:
            result = check()
            if result:
                return result
        except (OSError, requests.RequestException):
            pass
        time.sleep(0.02)
    raise TimeoutError("test service did not become ready")


def _port(pid):
    # Observe the listener actually owned by the child. No bind/release/rebind.
    descriptors = Path(f"/proc/{pid}/fd")
    inodes = {
        os.readlink(fd)[8:-1]
        for fd in descriptors.iterdir()
        if os.readlink(fd).startswith("socket:[")
    }
    for row in Path(f"/proc/{pid}/net/tcp").read_text().splitlines()[1:]:
        fields = row.split()
        if fields[3] == "0A" and fields[9] in inodes:
            return int(fields[1].split(":")[1], 16)


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    binary = os.environ.get("OGMEM_TEST_AGFS_BINARY")
    redis = os.environ.get("OGMEM_TEST_REDIS_SERVER")
    library = os.environ.get("AGFS_NATIVE_LIBRARY")
    if not binary or not redis or not library:
        pytest.skip("requires compiled AGFS, native library, and Redis server")
    root = tmp_path_factory.mktemp("cache-pathlock")
    sock = str(root / "redis.sock")
    with (root / "redis.log").open("wb") as log:
        cache = subprocess.Popen(
            [
                redis,
                "--port",
                "0",
                "--unixsocket",
                sock,
                "--dir",
                str(root),
                "--appendonly",
                "yes",
                "--appendfsync",
                "always",
                "--maxmemory-policy",
                "noeviction",
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        server = None
        try:
            _wait(lambda: Path(sock).exists(), cache)
            configs = {}
            for transport in ("http", "native"):
                storage = root / transport
                storage.mkdir()
                config = root / f"{transport}.yaml"
                config.write_text(
                    yaml.safe_dump(
                        {
                            "server": {"address": "127.0.0.1:0"},
                            "cache": {
                                "provider": "redis",
                                "command_timeout_ms": 1000,
                                "params": {"endpoints": ["unix://" + sock]},
                            },
                            "pathlock": {
                                "backend": "cache",
                                "namespace": transport,
                                "lease_ms": 1000,
                            },
                            "cachefs": {
                                "enabled": transport == "http",
                                "namespace": transport,
                                "mounts": ["/local"],
                            },
                            "plugins": {
                                "localfs": {
                                    "enabled": True,
                                    "path": "/local",
                                    "config": {"local_dir": str(storage)},
                                }
                            },
                        }
                    )
                )
                configs[transport] = dict(
                    agfs_transport=transport,
                    agfs_native_library=library,
                    agfs_native_config=str(config),
                    agfs_base_url="",
                    pathlock_backend="cache",
                )
            with (root / "agfs.log").open("wb") as server_log:
                server = subprocess.Popen(
                    [binary, "-c", configs["http"]["agfs_native_config"]],
                    stdout=server_log,
                    stderr=subprocess.STDOUT,
                )
                port = _wait(lambda: _port(server.pid), server)
                configs["http"]["agfs_base_url"] = f"http://127.0.0.1:{port}"
                configs["_redis_pid"] = cache.pid
                configs["_redis_sock"] = sock
                yield configs
        finally:
            for process in (server, cache):
                if process is not None:
                    process.terminate()
                    try:
                        process.wait(10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(5)


def _connect(config):
    client = create_agfs_client(SimpleNamespace(**config))
    if config["agfs_transport"] == "http":
        client.session.trust_env = False
    return client, AGFSContextFS(client, mount_prefix="/local")


def _worker(config, uri, start, count):
    client, fs = _connect(config)
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    start.wait(10)
    for _ in range(count):
        with fs.resource_mutation_lock(uri, ctx) as lease:
            path = lease.node_path + "counter"
            try:
                current = int(client.read(path))
            except Exception as exc:
                if not fs._is_not_found_error(exc):
                    raise
                current = 0
            fs._mkdir_p(lease.node_path)
            lease.ensure_owned()
            client.write(path, str(current + 1).encode())


@pytest.mark.parametrize("transport", ["http", "native"])
def test_multiprocess_mutual_exclusion(stack, transport):
    config = stack[transport]
    uri = f"ctx://acme/users/alice/memories/preferences/{uuid.uuid4().hex}"
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    workers = [ctx.Process(target=_worker, args=(config, uri, start, 5)) for _ in range(3)]
    try:
        for worker in workers:
            worker.start()
        start.set()
        for worker in workers:
            worker.join(30)
            assert worker.exitcode == 0
        client, fs = _connect(config)
        assert int(client.read(fs._uri_to_agfs_path(uri) + "counter")) == 15
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.kill()
            worker.join(5)


@pytest.mark.parametrize("transport", ["http", "native"])
def test_renewal_and_expired_owner_publication_revocation(stack, transport):
    client, fs = _connect(stack[transport])
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = f"ctx://acme/users/alice/memories/preferences/{uuid.uuid4().hex}"
    backend = client._pathlock_backend
    node = fs._uri_to_agfs_path(uri)
    with fs.resource_mutation_lock(uri, ctx) as lease:
        time.sleep(1.4)  # Exceeds the one-second lease; renewer must keep ownership.
        lease.ensure_owned()
        other = uuid.uuid4().hex
        assert (
            backend.execute("acquire", ctx.account_id, node.rstrip("/"), other)["status"]
            == "conflict"
        )
        # Cache leases have a token-specific staging directory, no canonical lock file.
        assert not fs._owns_resource_mutation_lock(
            fs._resource_mutation_lock_path(node), lease.owner_token
        )
    old = uuid.uuid4().hex
    assert backend.execute("acquire", "acme", node.rstrip("/"), old)["status"] == "pending"
    assert backend.execute("activate", "acme", node.rstrip("/"), old)["status"] == "acquired"
    staging = fs._resource_mutation_lock_path(node) + "-" + old
    fs._mkdir_p(staging)
    source = staging + "/.publish-old"
    client.write(source, b"stale")
    extra = fs._resource_mutation_publish_paths(node, old)[0]
    fs._mkdir_p(extra)
    time.sleep(1.1)  # Simulate a crashed process that never renews.
    with fs.resource_mutation_lock(uri, ctx) as lease:
        lease.ensure_owned()
        with pytest.raises(Exception):
            client.mv(source, node + "content.md")
        assert backend.execute("release", "acme", node.rstrip("/"), old)["status"] == "lost"
        lease.ensure_owned()
        with pytest.raises(Exception):
            client.stat(extra)


@pytest.mark.parametrize("backend", ["filesystem", "local", "", "unknown"])
def test_other_backends_keep_original_file_protocol(stack, backend):
    config = dict(stack["http"], pathlock_backend=backend)
    client, fs = _connect(config)
    assert "_pathlock_backend" not in vars(client)
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = f"ctx://acme/users/alice/memories/preferences/{uuid.uuid4().hex}"
    with fs.resource_mutation_lock(uri, ctx) as lease:
        assert fs._owns_resource_mutation_lock(lease.lock_path, lease.owner_token)
        assert client.read(lease.lock_path + "/transaction.json")


@pytest.mark.parametrize("transport", ["http", "native"])
def test_code_resource_and_outbox_publication(stack, transport):
    from dataclasses import replace

    from commit.outbox_store import OutboxStore
    from tests.unit.fs.test_agfs_context_fs import _atomic_code_node

    client, fs = _connect(stack[transport])
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    outbox = OutboxStore(client=client, fs=fs, mount_prefix="/local")
    node = replace(_atomic_code_node(), uri="ctx://acme/resources/" + uuid.uuid4().hex)
    fs.write_node_with_outbox(node, ctx, outbox.build_write_event(node))
    assert fs.read_node(node.uri, ctx).content == node.content
    updated = replace(
        node, metadata=dict(node.metadata, _expected_version=1, description="updated metadata")
    )
    fs.write_node_with_outbox(updated, ctx, outbox.build_write_event(updated))
    current = fs.read_node(node.uri, ctx)
    assert current.content == updated.content
    assert current.metadata["version"] == 2
    assert current.metadata["description"] == "updated metadata"


@pytest.mark.parametrize("transport", ["http", "native"])
def test_cache_failure_does_not_fall_back_to_file_lock(stack, transport):
    import signal

    client, fs = _connect(stack[transport])
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = f"ctx://acme/users/alice/memories/preferences/{uuid.uuid4().hex}"
    entered = False
    try:
        with pytest.raises(Exception):
            with fs.resource_mutation_lock(uri, ctx) as lease:
                entered = True
                os.kill(stack["_redis_pid"], signal.SIGSTOP)
                lease.ensure_owned()
                pytest.fail("unconfirmed owner must not run protected writes")
    finally:
        os.kill(stack["_redis_pid"], signal.SIGCONT)
    assert entered
    assert not fs._owns_resource_mutation_lock(
        fs._resource_mutation_lock_path(fs._uri_to_agfs_path(uri)), "any-owner"
    )


@pytest.mark.parametrize("transport", ["http", "native"])
def test_outbox_nonblocking_claim_and_projection(stack, transport):
    from concurrent.futures import ThreadPoolExecutor
    from copy import deepcopy
    from dataclasses import replace

    from commit.outbox_store import OutboxStore
    from index.outbox_worker import OutboxWorker
    from providers.embedder.mock_embedder import MockEmbedder
    from providers.vector_index.in_memory_index import InMemoryVectorIndex
    from tests.unit.fs.test_agfs_context_fs import _atomic_code_node

    client, fs = _connect(stack[transport])
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    store = OutboxStore(client, fs, mount_prefix="/local")
    node = replace(_atomic_code_node(), uri="ctx://acme/resources/" + uuid.uuid4().hex)
    event = store.build_write_event(node)
    fs.write_node_with_outbox(node, ctx, event)
    other_client, other_fs = _connect(stack[transport])
    other = OutboxStore(other_client, other_fs, mount_prefix="/local")

    def competing_claim():
        try:
            with other.claim_processing_event(deepcopy(event), node.uri, "second") as acquired:
                return acquired
        except TimeoutError:
            return "lock_conflict"

    # Release the held lock before joining the worker, including on wait timeout.
    with ThreadPoolExecutor(max_workers=1) as pool:
        # Default zero timeout must attempt once, succeed if free, and report conflict
        # through the existing TimeoutError path instead of rejecting the argument.
        with store.processing_lock(node.uri):
            # Future.result's own TimeoutError must fail the test, rather than
            # masquerading as the business call's nonblocking lock conflict.
            assert pool.submit(competing_claim).result(timeout=5) == "lock_conflict"
    index = InMemoryVectorIndex(dimension=16)
    worker = OutboxWorker(index, MockEmbedder(16), fs=fs)
    stats = worker.run_once(store, [ctx.account_id], "first", [(event.uri, event)])
    assert stats["succeeded"] == 1
    assert index._records
    assert worker.run_once(other, [ctx.account_id], "second", [(event.uri, event)])["skipped"] == 1


@pytest.mark.parametrize("transport", ["http", "native"])
def test_slow_recovery_keeps_pending_lease_and_retires_old_sources(stack, transport, monkeypatch):
    client, fs = _connect(stack[transport])
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = "ctx://acme/resources/" + uuid.uuid4().hex
    backend = client._pathlock_backend
    node = fs._uri_to_agfs_path(uri)
    old = uuid.uuid4().hex
    assert backend.execute("acquire", "acme", node.rstrip("/"), old)["status"] == "pending"
    old_source = fs._resource_mutation_publish_paths(node, old)[0]
    fs._mkdir_p(old_source)
    time.sleep(1.1)
    remove = client.rm

    def slow_remove(path, **kwargs):
        if path == old_source:
            time.sleep(1.5)  # Recovery exceeds the authority's one-second lease.
            assert backend.execute("acquire", "acme", node.rstrip("/"), uuid.uuid4().hex)["status"] == "conflict"
        return remove(path, **kwargs)

    monkeypatch.setattr(client, "rm", slow_remove)
    with fs.resource_mutation_lock(uri, ctx, timeout_seconds=0) as lease:
        lease.ensure_owned()
        with pytest.raises(Exception):
            client.stat(old_source)


@pytest.mark.parametrize("transport", ["http", "native"])
def test_committed_publication_survives_release_response_loss(stack, transport, monkeypatch):
    client, fs = _connect(stack[transport])
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = "ctx://acme/resources/" + uuid.uuid4().hex
    backend = client._pathlock_backend
    execute = backend.execute

    def lose_release_response(op, *args):
        result = execute(op, *args)
        if op == "release":
            raise TimeoutError("release executed but response lost")
        return result

    monkeypatch.setattr(backend, "execute", lose_release_response)
    with fs.resource_mutation_lock(uri, ctx, timeout_seconds=0) as lease:
        fs._mkdir_p(lease.node_path)
        client.write(lease.lock_path + "/candidate", b"committed")
        lease.ensure_owned()
        client.mv(lease.lock_path + "/candidate", lease.node_path + "content.md")
    assert client.read(fs._uri_to_agfs_path(uri) + "content.md") == b"committed"
    with fs.resource_mutation_lock(uri, ctx, timeout_seconds=0) as successor:
        successor.ensure_owned()


@pytest.mark.parametrize("transport", ["http", "native"])
def test_agent_event_nonblocking_claim(stack, transport):
    from dataclasses import asdict

    from commit.outbox_store import OutboxStore
    from core.models import OutboxEvent

    client, fs = _connect(stack[transport])
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = "ctx://acme/resources/" + uuid.uuid4().hex
    store = OutboxStore(client, fs, mount_prefix="/local")
    event = OutboxEvent(event_id=uuid.uuid4().hex, event_type="AGENT_MEMORY",
                        uri=uri, payload={"context": asdict(ctx)}, status="PENDING")
    fs._mkdir_p(fs._uri_to_agfs_path(uri) + ".outbox")
    store.persist_event(event)
    with store.claim_agent_event(event, "first") as acquired:
        assert acquired
        other_client, other_fs = _connect(stack[transport])
        other = OutboxStore(other_client, other_fs, mount_prefix="/local")
        with other.claim_agent_event(event, "second") as overlapping:
            assert overlapping is False


def _redis_command(stack, *args):
    import socket

    encoded = [str(arg).encode() for arg in args]
    wire = b"*" + str(len(encoded)).encode() + b"\r\n"
    wire += b"".join(b"$" + str(len(arg)).encode() + b"\r\n" + arg + b"\r\n" for arg in encoded)
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(3)
        connection.connect(stack["_redis_sock"])
        connection.sendall(wire)
        with connection.makefile("rb") as response:
            line = response.readline()
            if line.startswith(b"-"):
                raise RuntimeError(line.decode())
            return line


@pytest.mark.parametrize("transport", ["http", "native"])
def test_real_batch_preserves_per_owner_outcomes_with_corrupt_records(stack, transport):
    import hashlib

    client, fs = _connect(stack[transport])
    backend = client._pathlock_backend
    leases = []
    for _ in range(4):
        path = fs._uri_to_agfs_path("ctx://acme/resources/" + uuid.uuid4().hex).rstrip("/")
        owner = uuid.uuid4().hex
        assert backend.execute("acquire", "acme", path, owner)["status"] == "pending"
        leases.append({"path": path, "owner": owner})
    assert backend.execute("activate", "acme", leases[1]["path"], leases[1]["owner"])["status"] == "acquired"
    prefix = "ogmemory:pathlock:" + transport + ":{" + hashlib.sha256(b"acme").hexdigest() + "}:"
    corrupt = prefix + hashlib.sha256(leases[2]["path"].encode()).hexdigest()
    wrong_type = prefix + hashlib.sha256(leases[3]["path"].encode()).hexdigest()
    _redis_command(stack, "SET", corrupt, "{broken")
    _redis_command(stack, "DEL", wrong_type)
    _redis_command(stack, "LPUSH", wrong_type, "list")
    assert backend.refresh_many("acme", leases) == ["pending", "acquired", "error", "error"]
    backend.execute("release", "acme", leases[1]["path"], leases[1]["owner"])
    _redis_command(stack, "DEL", corrupt, wrong_type)


@pytest.mark.parametrize("transport", ["http", "native"])
def test_shared_batch_renewal_keeps_survivors_owned(stack, transport, monkeypatch):
    from contextlib import ExitStack
    from threading import Event

    client, fs = _connect(stack[transport])
    backend = client._pathlock_backend
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    batch_seen = Event()
    refresh = backend.refresh_many

    def observed(scope, leases, **kwargs):
        statuses = refresh(scope, leases, **kwargs)
        if len(leases) > 1:
            batch_seen.set()
        return statuses

    monkeypatch.setattr(backend, "refresh_many", observed)
    with pytest.raises(RuntimeError, match="lost"):
        with ExitStack() as locks:
            leases = [locks.enter_context(fs.resource_mutation_lock(
                "ctx://acme/resources/" + uuid.uuid4().hex, ctx, timeout_seconds=0,
            )) for _ in range(20)]
            assert batch_seen.wait(3)
            time.sleep(1.2)
            for lease in leases:
                lease.ensure_owned()
            retired = leases[0]
            backend.execute("release", "acme", retired.node_path.rstrip("/"), retired.owner_token)
            assert retired._lost.wait(3)
            for lease in leases[1:]:
                lease.ensure_owned()


def test_native_cache_probe_with_disabled_native_backend_fails_without_crash(stack, tmp_path):
    import sys

    config = tmp_path / "disabled-native.yaml"
    config.write_text("plugins: {}\n")
    # A fresh process is essential: the module fixture may already have enabled
    # the process-global native Runtime. Never load a second Go image to isolate it.
    code = """
import sys
from types import SimpleNamespace
from pyagfs.exceptions import AGFSClientError
from fs.agfs_adapter.client import create_agfs_client
try:
    create_agfs_client(SimpleNamespace(
        agfs_transport='native', agfs_native_library=sys.argv[1],
        agfs_native_config=sys.argv[2], pathlock_backend='cache'))
except AGFSClientError as error:
    assert 'ownership is not confirmed' in str(error), str(error)
else:
    raise AssertionError('disabled backend accepted')
"""
    result = subprocess.run([sys.executable, "-c", code, stack["native"]["agfs_native_library"], str(config)],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)


def _check_native_cache_consumers(library, config, cachefs_enabled, backend, observe_timing):
    import ctypes as c
    import json

    from pyagfs.exceptions import AGFSClientError

    from fs.agfs_adapter.client import NativeAGFSClient

    cfg = SimpleNamespace(agfs_transport="native", agfs_native_library=library,
                          agfs_native_config=config, pathlock_backend=backend)
    client = create_agfs_client(cfg)
    second = create_agfs_client(cfg)
    lib = client.lib
    lib.AGFS_CacheStats.argtypes, lib.AGFS_CacheStats.restype = [], c.c_void_p
    lib.AGFS_Shutdown.argtypes, lib.AGFS_Shutdown.restype = [], c.c_void_p
    try:
        stats = json.loads(client._string(lib.AGFS_CacheStats()))
        assert ("/local" in stats) == cachefs_enabled, stats
        if cachefs_enabled:
            assert stats["/local"].get("TimingEnabled") is observe_timing, stats
        assert hasattr(client, "_pathlock_backend") == (cfg.pathlock_backend == "cache")
        if cfg.pathlock_backend == "cache":
            assert client.pathlock_execute({"op": "probe"})["status"] == "ready"
        else:
            try:
                client.pathlock_execute({"op": "probe"})
            except AGFSClientError:
                pass
            else:
                raise AssertionError("CacheFS implicitly enabled cache PathLock")
        client.write("/local/body", b"old")
        assert client.read("/local/body") == b"old"
        mount_only = Path(cfg.agfs_native_config).with_name("mount-only.yaml")
        settings = yaml.safe_load(Path(cfg.agfs_native_config).read_text())
        mount_only.write_text(yaml.safe_dump({"plugins": settings["plugins"]}))
        plain = NativeAGFSClient(cfg.agfs_native_library, mount_only)
        try:
            assert plain.read("/local/body") == b"old"
        finally:
            plain.close()
        before = json.loads(client._string(lib.AGFS_CacheStats()))
        assert second.read("/local/body") == b"old"
        after = json.loads(client._string(lib.AGFS_CacheStats()))
        if cachefs_enabled:
            assert after["/local"]["Hits"] == before["/local"]["Hits"] + 1, (before, after)
            assert after["/local"]["Failures"] == 0, after
            for field in ("ReadLockWaitNs", "MutationLockWaitNs", "BackendReadNs"):
                assert (after["/local"][field] > 0) is observe_timing, (field, after)
        client.write("/local/body", b"new")
        assert second.read("/local/body") == b"new"
        client.ls("/local")
        second.ls("/local")
        client.write("/local/added", b"added")
        assert "added" in {entry["name"] for entry in second.ls("/local")}
        if cachefs_enabled:
            settings = yaml.safe_load(Path(cfg.agfs_native_config).read_text())
            settings["cachefs"]["enabled"] = False
            Path(cfg.agfs_native_config).write_text(yaml.safe_dump(settings))
            try:
                create_agfs_client(cfg)
            except AGFSClientError as error:
                assert "Conflicting native cache consumer configuration" in str(error), str(error)
            else:
                raise AssertionError("disabled config reused active CacheFS")
    finally:
        second.close()
        client.close()
        error = lib.AGFS_Shutdown()
        assert not error, client._string(error)


@pytest.mark.parametrize("cachefs_enabled,backend", [
    (True, None), (True, "filesystem"), (True, "other"),
    (True, "cache"), (False, "cache"), (False, None),
])
@pytest.mark.parametrize("observe_timing", [False, True])
def test_native_cachefs_and_pathlock_configure_independently(stack, tmp_path, cachefs_enabled, backend, observe_timing):
    config = tmp_path / "native.yaml"
    settings = yaml.safe_load(Path(stack["native"]["agfs_native_config"]).read_text())
    settings["plugins"]["localfs"]["config"]["local_dir"] = str(tmp_path)
    settings["cachefs"]["enabled"] = cachefs_enabled
    settings["cachefs"]["observe_timing"] = observe_timing
    if backend is None:
        del settings["pathlock"]
    else:
        settings["pathlock"]["backend"] = backend
    config.write_text(yaml.safe_dump(settings))
    # Each combination gets a fresh Go runtime, with one library image per process.
    process = multiprocessing.get_context("spawn").Process(
        target=_check_native_cache_consumers,
        args=(stack["native"]["agfs_native_library"], str(config), cachefs_enabled,
              backend or "filesystem", observe_timing),
    )
    process.start()
    try:
        process.join(30)
        assert not process.is_alive(), "native cache consumer check timed out"
        assert process.exitcode == 0, process.exitcode
    finally:
        if process.is_alive():
            process.kill()
        process.join(5)


@pytest.mark.parametrize("transport", ["http", "native"])
def test_stalled_account_does_not_expire_healthy_account_on_same_authority(stack, transport, monkeypatch):
    from threading import Event

    client, fs = _connect(stack[transport])
    backend = client._pathlock_backend
    refresh = backend.refresh_many
    blocked, resume = Event(), Event()
    slow_ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    healthy_ctx = RequestContext("bravo", "alice", "agent", "session", "trace")

    def stalled(scope, leases, **kwargs):
        if scope == "acme":
            blocked.set()
            assert resume.wait(4)
        return refresh(scope, leases, **kwargs)

    monkeypatch.setattr(backend, "refresh_many", stalled)
    with pytest.raises(RuntimeError, match="lost"):
        with fs.resource_mutation_lock("ctx://acme/resources/" + uuid.uuid4().hex, slow_ctx) as slow:
            try:
                with fs.resource_mutation_lock("ctx://bravo/resources/" + uuid.uuid4().hex, healthy_ctx) as healthy:
                    assert blocked.wait(2)
                    # Keep the first account's request blocked beyond its lease;
                    # the same authority must still renew the other account.
                    assert slow._lost.wait(2)
                    time.sleep(0.4)
                    healthy.ensure_owned()
                    assert backend.execute("acquire", "bravo", healthy.node_path.rstrip("/"), uuid.uuid4().hex)["status"] == "conflict"
            finally:
                resume.set()


@pytest.mark.parametrize("transport", ["http", "native"])
@pytest.mark.parametrize("prefix", ["/local/accounts/archive", "/local/accounts/acme/accounts/snapshots", "/local/租户"])
def test_custom_mount_prefix_carries_account_root_through_lock_lifecycle(stack, transport, prefix, monkeypatch):
    from threading import Event

    client, _ = _connect(stack[transport])
    fs = AGFSContextFS(client, mount_prefix=prefix)
    backend = client._pathlock_backend
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = "ctx://acme/resources/" + uuid.uuid4().hex
    renewed = Event()
    refresh = backend.refresh_many

    def observed(scope, leases, **kwargs):
        assert kwargs["mount_prefix"] == prefix
        statuses = refresh(scope, leases, **kwargs)
        if statuses == ["acquired"]:
            renewed.set()
        return statuses

    monkeypatch.setattr(backend, "refresh_many", observed)
    with fs.resource_mutation_lock(uri, ctx, timeout_seconds=0) as lease:
        assert renewed.wait(5)
        lease.ensure_owned()
        assert backend.execute("acquire", "acme", lease.node_path.rstrip("/"), uuid.uuid4().hex, prefix)["status"] == "conflict"
        with pytest.raises(Exception):
            backend.execute("acquire", "other", lease.node_path.rstrip("/"), uuid.uuid4().hex, prefix)
    # Successful re-entry also exercises release with the same explicit prefix.
    with fs.resource_mutation_lock(uri, ctx, timeout_seconds=0) as lease:
        lease.ensure_owned()


@pytest.mark.parametrize("transport", ["http", "native"])
@pytest.mark.parametrize("character,segments", [("界", 22), ("😀", 15)], ids=["bmp", "supplementary"])
def test_long_unicode_prefix_can_acquire_activate_and_renew(stack, transport, character, segments, monkeypatch):
    import json
    from threading import Event

    from fs.agfs_adapter.pathlock_request import MAX_REQUEST_BYTES

    prefix = "/local" + ("/" + character * 45) * segments
    client, _ = _connect(stack[transport])
    fs = AGFSContextFS(client, mount_prefix=prefix)
    backend = client._pathlock_backend
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    renewed = Event()
    refresh = backend.refresh_many
    bodies = []
    if transport == "http":
        post = client.session.post

        def capture(url, **kwargs):
            if url.endswith("/pathlocks"):
                body = kwargs["data"]
                assert len(body) <= MAX_REQUEST_BYTES
                bodies.append(json.loads(body))
                assert character.encode("utf-8") in body
            return post(url, **kwargs)

        monkeypatch.setattr(client.session, "post", capture)

    def observed(scope, leases, **kwargs):
        statuses = refresh(scope, leases, **kwargs)
        if statuses == ["acquired"]:
            renewed.set()
        return statuses

    monkeypatch.setattr(backend, "refresh_many", observed)
    with fs.resource_mutation_lock("ctx://acme/resources/" + uuid.uuid4().hex, ctx, timeout_seconds=0) as lease:
        assert len(lease.node_path.encode("utf-8")) < 4096
        assert renewed.wait(5)
        lease.ensure_owned()
    if transport == "http":
        assert {body["op"] for body in bodies} >= {"acquire", "activate", "owned", "refresh_batch", "release"}


@pytest.mark.parametrize("transport", ["http", "native"])
@pytest.mark.parametrize("character", ["界", "😀"])
def test_maximum_path_length_single_lease_can_renew(stack, transport, character):
    # Test the coordination boundary without filesystem staging suffixes, which
    # have their own OS path length limit beyond the authority's 4096-byte path.
    client, _ = _connect(stack[transport])
    backend = client._pathlock_backend
    prefix = "/local" + ("/" + character * 45) * 21
    root = prefix + "/accounts/acme/"
    path = root + "x" * (4096 - len(root.encode("utf-8")))
    assert len(path.encode("utf-8")) == 4096
    owner = uuid.uuid4().hex
    assert backend.execute("acquire", "acme", path, owner, prefix)["status"] == "pending"
    try:
        assert backend.execute("activate", "acme", path, owner, prefix)["status"] == "acquired"
        assert backend.refresh_many("acme", [{"path": path, "owner": owner}], mount_prefix=prefix, deadline=time.monotonic()+0.3) == ["acquired"]
    finally:
        assert backend.execute("release", "acme", path, owner, prefix)["status"] == "released"


@pytest.mark.parametrize("transport", ["http", "native"])
@pytest.mark.parametrize("body", [
    b'{"op":"probe","surprise":true}',
    b'{"op":"refresh_batch","leases":[{"path":"x","owner":"x","surprise":true}]}',
    b'{"op":"probe"} {}',
    b'{"op":"probe"} trailing',
    b'{"op":"probe","path":"' + b'x' * 17000 + b'"}',
])
def test_transport_rejects_invalid_pathlock_request(stack, transport, body):
    import ctypes

    client, _ = _connect(stack[transport])
    if transport == "native":
        result = client._json("PathLock", ctypes.c_char_p(body))
        assert result == {"error": "invalid pathlock request"}
    else:
        response = client.session.post(client.api_base + "/pathlocks", data=body)
        try:
            assert response.status_code == 400
            assert response.json() == {"error": "invalid pathlock request"}
        finally:
            response.close()
