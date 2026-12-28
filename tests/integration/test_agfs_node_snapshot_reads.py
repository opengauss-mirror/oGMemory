"""Independent AGFS readers observe complete Atlas preference revisions."""

import json
import multiprocessing
import os
import socket
import subprocess
import time
import traceback
from pathlib import Path

import pytest
import requests
import yaml

from core.models import ContextNode, RequestContext
from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
from pyagfs import AGFSClient


FINAL_VERSION = 17


def _runtime(address, account):
    client = AGFSClient(address)
    client.session.trust_env = False
    client.session.proxies.clear()
    return client, AGFSContextFS(client, mount_prefix="/local"), RequestContext(
        account, "ben", "main", "atlas-release", "snapshot-check")


def _preference(ctx, version):
    facts = "Atlas 每周五北京时间19点发布，包管理工具统一使用 npm。"
    if version >= 2:
        facts += "发布前必须运行 npm test。"
    if version >= 3:
        facts += f"已完成第{version - 2}次发布准备确认。"
    return ContextNode(
        uri=f"ctx://{ctx.account_id}/users/ben/memories/preferences/atlas_release_schedule",
        context_type="MEMORY", category="preference", level=2,
        owner_space=ctx.user_space_name(), abstract=facts,
        overview="## Atlas 发布约定\n" + facts,
        content="# Atlas 发布习惯\n\n" + facts,
        metadata={"_expected_version": version - 1, "routing_key": "atlas_release_schedule",
                  "object_name": "release_schedule", "scope_ref": "Atlas", "who": "ben"},
    )


def _assert_revision(node, ctx):
    version = node.metadata["version"]
    assert 1 <= version <= FINAL_VERSION
    expected = _preference(ctx, version)
    assert (node.uri, node.abstract, node.overview, node.content) == (
        expected.uri, expected.abstract, expected.overview, expected.content)
    assert {key: node.metadata[key] for key in ("routing_key", "object_name", "scope_ref", "who")} == {
        key: expected.metadata[key] for key in ("routing_key", "object_name", "scope_ref", "who")}
    return version


def _exercise(mode, address, account, ready, finished, output):
    result = {"mode": mode, "pid": os.getpid(), "operations": []}
    client = None
    try:
        client, fs, ctx = _runtime(address, account)
        uri = _preference(ctx, 1).uri
        ready.wait(timeout=30)
        if mode == "writer":
            for version in range(2, FINAL_VERSION + 1):
                started = time.monotonic_ns()
                fs.write_node(_preference(ctx, version), ctx)
                result["operations"].append({"start_ns": started, "end_ns": time.monotonic_ns(),
                                             "version": version})
        else:
            while not finished.is_set() or len(result["operations"]) < 24:
                started = time.monotonic_ns()
                node = (fs.read_node(uri, ctx) if mode == "read_node"
                        else fs.read_node_fields(uri, ctx, "all"))
                ended = time.monotonic_ns()
                version = _assert_revision(node, ctx)
                result["operations"].append({"start_ns": started, "end_ns": ended, "version": version})
        result["success"] = True
    except BaseException:
        result["error"] = traceback.format_exc()
        raise
    finally:
        if mode == "writer":
            finished.set()
        if client is not None:
            client.session.close()
        Path(output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.fixture
def native_agfs(tmp_path, request):
    binary = os.environ.get("OGMEM_TEST_AGFS_BINARY")
    if not binary:
        pytest.skip("set OGMEM_TEST_AGFS_BINARY to compiled AGFS")
    root = Path(__file__).resolve().parents[2]
    config = yaml.safe_load((root / "config/agfs/config.reference.yaml").read_text(encoding="utf-8"))
    cache_url = os.environ.get("OGMEM_TEST_CACHE_REDIS_URL")
    if cache_url:
        config["cache"] = {"provider": "redis", "command_timeout_ms": 500,
                           "params": {"endpoints": [cache_url]}}
        config["cachefs"] = {"enabled": True, "namespace": "snapshot-test", "mounts": ["/local"]}
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config["server"]["address"] = f"127.0.0.1:{port}"
    data = tmp_path / "agfs"
    data.mkdir()
    config["plugins"]["localfs"]["config"]["local_dir"] = str(data)
    backend = getattr(request, "param", None)
    if backend in {"sqlfs", "tidb"}:
        options = {"backend": "sqlite", "db_path": str(tmp_path / "registry.db")}
        if backend == "tidb":
            # SQLFS's existing utf8mb4 path primary key requires max-index-length = 12288.
            dsn = os.environ.get("OGMEM_TEST_TIDB_DSN")
            if not dsn:
                pytest.skip("set OGMEM_TEST_TIDB_DSN to an empty, disposable TiDB test database")
            options = {"backend": "tidb", "dsn": dsn}
        config["plugins"]["sqlfs"] = {
            "enabled": True, "path": "/sqlfs",
            "config": {**options, "cache_ttl_seconds": 600},
        }
    cfg = tmp_path / "agfs.yaml"
    cfg.write_text(yaml.safe_dump(config), encoding="utf-8")
    address = f"http://127.0.0.1:{port}"
    log_path = tmp_path / "server.log"
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen([binary, "-c", str(cfg)], stdout=log, stderr=log)
        try:
            with requests.Session() as client:
                client.trust_env = False
                deadline = time.monotonic() + 15
                while True:
                    assert proc.poll() is None, log_path.read_text(encoding="utf-8")
                    try:
                        mount = "/sqlfs" if backend in {"sqlfs", "tidb"} else "/local"
                        if client.get(address + "/api/v1/stat", params={"path": mount}, timeout=.25).ok:
                            break
                    except requests.RequestException:
                        pass
                    assert time.monotonic() < deadline, log_path.read_text(encoding="utf-8")
            yield address, tmp_path, proc.pid
        finally:
            if proc.poll() is None:
                proc.terminate()
            exit_code = proc.wait(timeout=10)
            evidence = {"pid": proc.pid, "exit_code": exit_code, "port": port, "directory": str(tmp_path)}
            (tmp_path / "server-exit.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
            print("AGFS_EXIT " + json.dumps(evidence))


@pytest.mark.parametrize("mode", ["vector", "graph", "scene"])
def test_dreaming_recall_recovers_after_server_restart(native_agfs, mode):
    import errno
    import signal
    from urllib.parse import urlsplit

    from core.models import LeafHit, TypedQuery
    from pyagfs.exceptions import AGFSClientError
    from retrieval.context_reader import ContextReader
    from retrieval.result_ranker import ResultRanker

    address, directory, pid = native_agfs
    client, fs, ctx = _runtime(address, "recall-recovery")
    fs.dreaming_enabled = True
    restarted = None
    try:
        node = _preference(ctx, 1)
        fs.write_node(node, ctx)
        metadata = {"graph": {"retrieval_origin": "graph_neighbor"},
                    "scene": {"scene_expanded": True}}.get(mode, {})
        hit = LeafHit(node.uri + "/content.md", 1., 2, category=node.category,
                      owner_space=node.owner_space, abstract=node.abstract, metadata=metadata)
        reader = ContextReader(fs)

        def assemble():
            return ResultRanker().assemble(TypedQuery("Atlas release", "MEMORY", [], top_k=1),
                [hit], None, ctx, fill_content_for_top_k=1, context_reader=reader,
                direct_evidence_reserve=.5 if mode == "scene" else None)

        assert [block.content_excerpt for block in assemble()] == [node.content]
        os.kill(pid, signal.SIGTERM)
        endpoint = urlsplit(address)
        deadline = time.monotonic() + 10
        while True:
            with socket.socket() as probe:
                probe.settimeout(.25)
                if probe.connect_ex((endpoint.hostname, endpoint.port)) == errno.ECONNREFUSED:
                    break
            assert time.monotonic() < deadline
            time.sleep(.01)
        with pytest.raises(AGFSClientError):
            assemble()

        log_path = directory / "restart.log"
        with log_path.open("w", encoding="utf-8") as log:
            restarted = subprocess.Popen([os.environ["OGMEM_TEST_AGFS_BINARY"], "-c", str(directory / "agfs.yaml")],
                                         stdout=log, stderr=log)
        deadline = time.monotonic() + 15
        while True:
            assert restarted.poll() is None, log_path.read_text(encoding="utf-8")
            try:
                if client.session.get(address + "/api/v1/stat", params={"path": "/local"}, timeout=.25).ok:
                    break
            except requests.RequestException:
                pass
            assert time.monotonic() < deadline
            time.sleep(.05)
        assert [block.content_excerpt for block in assemble()] == [node.content]
    finally:
        if restarted is not None:
            if restarted.poll() is None:
                restarted.terminate()
            restarted.wait(timeout=10)
        client.session.close()


@pytest.mark.parametrize("native_agfs", ["sqlfs"], indirect=True)
def test_sqlfs_registration_overwrites_binding_and_workspace_state(native_agfs):
    import sqlite3
    from pyagfs import AGFSClientError
    from server.control_plane_store import ControlPlaneStore
    from service.code_resource_lifecycle import CodeResourceLifecycleService
    from tests.unit.service.test_code_workspace_sync import _config, _ctx, _register, _service

    address, directory, _ = native_agfs
    client = AGFSClient(address)
    with client.session:
        client.session.trust_env = False
        store = ControlPlaneStore("/sqlfs", client=client)
        config = _config(code_workspace_allowed_roots=[str(directory)])
        lifecycle = CodeResourceLifecycleService(
            context_fs=AGFSContextFS(client, mount_prefix="/sqlfs"), outbox_store=object(), config=config,
        )
        service = _service(store, lifecycle, config=config)
        repo = directory / "repo"
        repo.mkdir()
        root_id = _register(service, repo)
        assert _register(service, repo) == root_id
        other = directory / "second"
        other.mkdir()
        _register(service, other, name="second")
        store.mutate_code_workspace_sync_state("acct", root_id, lambda state: {**state, "dirty": False})
        service.mark_dirty(root_id=root_id, ctx=_ctx())
        state = store.read_code_workspace_sync_state("acct", root_id)
        assert state["dirty"] and state["dirty_generation"] == 3
        # Reject an UPDATE of the published row, but allow staging and lock operations.
        with sqlite3.connect(directory / "registry.db") as db:
            db.execute(f"""CREATE TRIGGER reject_update BEFORE UPDATE OF data ON files
                WHEN OLD.path = '/accounts/acct/_system/code_workspace_sync/{root_id}.json'
                BEGIN SELECT RAISE(ABORT, 'injected update failure'); END""")
        with pytest.raises(AGFSClientError, match="injected update failure"):
            store.write_code_workspace_sync_state("acct", root_id, {**state, "dirty": False})
        assert store.read_code_workspace_sync_state("acct", root_id) == state


def _registration_store(transport, address, directory, mount="/sqlfs"):
    from fs.agfs_adapter.client import NativeAGFSClient
    from server.control_plane_store import ControlPlaneStore

    if transport == "local":
        return ControlPlaneStore("", local_root=str(directory / "agfs"))
    if transport == "native":
        client = NativeAGFSClient(os.environ["AGFS_NATIVE_LIBRARY"], directory / "agfs.yaml")
    else:
        client = AGFSClient(address)
        client.session.trust_env = False
    return ControlPlaneStore(mount, client=client)


def _native_claims(directory, action):
    from tests.unit.service.test_code_workspace_sync import FakeLifecycle, _config, _ctx, _service

    store = _registration_store("native", None, directory)
    service = _service(store, FakeLifecycle(), config=_config(code_workspace_allowed_roots=[str(directory)]))
    if action == "seed":
        service.register(path=str(directory / "seed"), ctx=_ctx("old"))
    elif action == "warm":
        assert {entry["name"] for entry in store._client.ls("/sqlfs/accounts")} == {"old"}
        assert len(store._client.ls("/sqlfs/accounts/old/_system/code_workspace_sync")) == 2
    elif action == "publish":
        for account in ("old", "new"):
            service.register(path=str(directory / account / "repo"), ctx=_ctx(account))
    else:
        # The ordinary listing is still stale in this very worker.
        assert {entry["name"] for entry in store._client.ls("/sqlfs/accounts")} == {"old"}
        assert len(store._client.ls("/sqlfs/accounts/old/_system/code_workspace_sync")) == 2
        for account in ("old", "new"):
            root = directory / account / "repo"
            for candidate in (root, root.parent, root / "child"):
                with pytest.raises(FileExistsError, match="conflicts with an existing registration"):
                    service.register(path=str(candidate), ctx=_ctx("contender"))
        assert store.list_code_workspace_sync_states("contender") == []
        assert service.register(path=str(directory / "sibling"), ctx=_ctx("contender"))["accepted"]


@pytest.mark.parametrize("native_agfs", ["sqlfs", "tidb"], indirect=True)
def test_native_sqlfs_claims_bypass_both_warm_directory_caches(native_agfs):
    from concurrent.futures import ProcessPoolExecutor

    if not os.environ.get("AGFS_NATIVE_LIBRARY"):
        pytest.skip("set AGFS_NATIVE_LIBRARY to compiled native AGFS")
    _, directory, _ = native_agfs
    for path in ("seed", "old/repo/child", "new/repo/child", "sibling"):
        (directory / path).mkdir(parents=True)
    spawn = multiprocessing.get_context("spawn")
    with (ProcessPoolExecutor(1, mp_context=spawn) as writer,
          ProcessPoolExecutor(1, mp_context=spawn) as reader):
        for worker, action in ((writer, "seed"), (reader, "warm"), (writer, "publish"), (reader, "claim")):
            worker.submit(_native_claims, directory, action).result(timeout=30)


def _hold_registration(transport, address, directory, mount, pipe):
    store = _registration_store(transport, address, directory, mount)
    with store.code_workspace_registration_lock():
        pipe.send(True)
        pipe.recv()


@pytest.mark.parametrize(("native_agfs", "mount", "holder"), [
    ("sqlfs", "/sqlfs", "http"), ("sqlfs", "/sqlfs", "native"),
    ("localfs", "/local", "local"), ("localfs", "/local", "native"), ("localfs", "/local", "http"),
], indirect=["native_agfs"])
def test_registration_recovers_after_killed_owner(native_agfs, mount, holder):
    from tests.unit.service.test_code_workspace_sync import FakeLifecycle, _config, _ctx, _service

    if holder == "native" and not os.environ.get("AGFS_NATIVE_LIBRARY"):
        pytest.skip("set AGFS_NATIVE_LIBRARY to compiled native AGFS")
    address, directory, _ = native_agfs
    spawn = multiprocessing.get_context("spawn")
    parent, child = spawn.Pipe()
    owner = spawn.Process(target=_hold_registration, args=(holder, address, directory, mount, child))
    store = _registration_store("http", address, directory, mount)
    owner.start()
    child.close()
    try:
        assert parent.poll(30)
        assert parent.recv()
        with pytest.raises(RuntimeError, match="registration is busy"):
            with store.code_workspace_registration_lock():
                pytest.fail("live owner lost the session")
    finally:
        owner.kill()
        owner.join(10)
        parent.close()
    assert owner.exitcode is not None and owner.exitcode != 0
    root = directory / "recovered"
    root.mkdir()
    service = _service(store, FakeLifecycle(), config=_config(code_workspace_allowed_roots=[str(directory)]))
    assert service.register(path=str(root), ctx=_ctx("other"))["accepted"]


@pytest.mark.parametrize("native_agfs", ["sqlfs"], indirect=True)
def test_disconnected_http_worker_cannot_overwrite_successor(native_agfs, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from pyagfs import AGFSClientError

    address, directory, _ = native_agfs
    owner = _registration_store("http", address, directory)
    successor = _registration_store("http", address, directory)
    binding_client = AGFSClient(address)
    binding_client.session.trust_env = False
    AGFSContextFS(binding_client, mount_prefix="/sqlfs")
    original_post = owner._client.session.post
    streams = []

    def post(*args, **kwargs):
        response = original_post(*args, **kwargs)
        if kwargs.get("stream"):
            streams.append(response)
        return response

    def publish():
        with successor.code_workspace_registration_lock():
            successor.write_code_workspace_sync_state("acct", "root", {"revision": 1})

    monkeypatch.setattr(owner._client.session, "post", post)
    with owner.code_workspace_registration_lock(), ThreadPoolExecutor(1) as executor:
        streams[0].close()
        executor.submit(publish).result(timeout=10)
        with pytest.raises(AGFSClientError, match="registration session closed"):
            owner.write_code_workspace_sync_state("acct", "root", {"revision": 2})
        with pytest.raises(AGFSClientError, match="registration session closed"):
            binding_client.write(owner.code_workspace_sync_path("acct", "root"), b"stale")
    assert successor.read_code_workspace_sync_state("acct", "root") == {"revision": 1}
    binding_client.session.close()


def test_parallel_atlas_preference_reads_keep_one_committed_revision(native_agfs):
    address, directory, server_pid = native_agfs
    account = "atlas-snapshot"
    client, fs, ctx = _runtime(address, account)
    fs.write_node(_preference(ctx, 1), ctx)
    assert _assert_revision(fs.read_node(_preference(ctx, 1).uri, ctx), ctx) == 1
    spawn = multiprocessing.get_context("spawn")
    ready, finished = spawn.Barrier(3), spawn.Event()
    modes = ("writer", "read_node", "read_node_fields")
    processes = [spawn.Process(target=_exercise, args=(
        mode, address, account, ready, finished, str(directory / f"{mode}.json"))) for mode in modes]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=90)
        results = [json.loads((directory / f"{mode}.json").read_text(encoding="utf-8")) for mode in modes]
        assert all(process.exitcode == 0 for process in processes), results
        assert all(result.get("success") for result in results), results
        writer, *readers = results
        summary = {"server_pid": server_pid, "writer_pid": writer["pid"],
                   "writes": len(writer["operations"]), "readers": []}
        for reader in readers:
            operations = reader["operations"]
            overlap = sum(any(max(read["start_ns"], write["start_ns"]) < min(read["end_ns"], write["end_ns"])
                              for write in writer["operations"]) for read in operations)
            summary["readers"].append({"mode": reader["mode"], "pid": reader["pid"], "reads": len(operations),
                                       "versions": sorted({read["version"] for read in operations}),
                                       "overlap_count": overlap})
        final = fs.read_node(_preference(ctx, 1).uri, ctx)
        summary["final_version"] = _assert_revision(final, ctx)
        summary["worker_exit_codes"] = {mode: process.exitcode for mode, process in zip(modes, processes)}
        evidence_path = directory / "snapshot-read-evidence.json"
        evidence_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print("AGFS_SNAPSHOT " + json.dumps({**summary, "evidence": str(evidence_path)}, ensure_ascii=False))
        assert summary["writes"] == FINAL_VERSION - 1
        assert summary["final_version"] == FINAL_VERSION
        assert all(reader["overlap_count"] > 0 for reader in summary["readers"])
        assert all(reader["reads"] >= 24 for reader in summary["readers"])
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
            if process.pid is not None:
                process.join(timeout=10)
        client.session.close()


@pytest.mark.parametrize("fault", ["none", "lost_move", "lost_cleanup"])
def test_session_lock_contention_reports_confirmed_rejection(native_agfs, monkeypatch, fault):
    from pyagfs.exceptions import AGFSClientError

    from fs.agfs_adapter.agfs_context_fs import AGFSWriteCompletionUnconfirmedError
    from fs.agfs_adapter.client import rejection_status
    from fs.sql_adapter.session_mutation import SessionMutationBusyError

    address, _, _ = native_agfs
    ctx = RequestContext("acme", "alice", "main", "session", "lock-test")
    uri = "ctx://acme/sessions/session/state.json"
    owner_client, contender_client = AGFSClient(address), AGFSClient(address)
    with owner_client.session, contender_client.session:
        owner_client.session.trust_env = contender_client.session.trust_env = False
        owner = AGFSContextFS(owner_client, mount_prefix="/local")
        contender = AGFSContextFS(contender_client, mount_prefix="/local")
        lock_path = contender._resource_mutation_lock_path(contender._uri_to_agfs_path(uri))
        outcomes = []
        original_move, original_remove = contender_client.mv, contender_client.rm

        def move(source, target):
            if target != lock_path:
                return original_move(source, target)
            try:
                return original_move(source, target)
            except AGFSClientError as exc:
                if fault == "lost_move" and not outcomes:
                    outcomes.append(None)
                    raise ConnectionError("move response lost") from None
                outcomes.append(rejection_status(exc))
                raise

        def remove(path, **kwargs):
            result = original_remove(path, **kwargs)
            if fault == "lost_cleanup" and path.startswith(lock_path + "-"):
                raise AGFSClientError("cleanup response lost")
            return result

        with owner.resource_mutation_lock(uri, ctx), monkeypatch.context() as patch:
            patch.setattr(contender_client, "mv", move)
            patch.setattr(contender_client, "rm", remove)
            error_type = SessionMutationBusyError if fault == "none" else AGFSWriteCompletionUnconfirmedError
            with pytest.raises(error_type):
                with contender.session_recovery_lock(uri, ctx, timeout_seconds=.3):
                    pytest.fail("contender acquired the held lock")
            assert 409 in outcomes

        with contender.session_recovery_lock(uri, ctx) as lease:
            lease.ensure_owned()


@pytest.mark.parametrize(("operation", "failure"), [
    ("create", "rejected"), ("create", "cleanup_lost"), ("create", "response_lost"),
    ("update", "rejected"), ("update", "cleanup_lost"), ("update", "lock_release_lost"),
    ("update", "response_lost"), ("delete", "rejected"), ("delete", "response_lost"),
])
def test_ordinary_node_mutation_failure_confirmation(native_agfs, monkeypatch, operation, failure):
    from dataclasses import replace

    from pyagfs.exceptions import AGFSClientError

    from core.errors import ConcurrentModificationError, NodeNotFoundError
    from fs.agfs_adapter.agfs_context_fs import AGFSWriteCompletionUnconfirmedError

    address, _, _ = native_agfs
    ctx = RequestContext("acme", "alice", "main", "session", "mutation-test")
    uri = "ctx://acme/agents/main/skills/imported/demo"
    original = ContextNode(uri, "SKILL", "skill", 0, "agent:main",
                           "Demo", "Demo", "# Original", {"_expected_version": 0})
    client = AGFSClient(address)
    with client.session:
        client.session.trust_env = False
        fs = AGFSContextFS(client, mount_prefix="/local")
        target = fs._uri_to_agfs_path(uri)
        existing = operation == "update" or (operation, failure) in {
            ("create", "rejected"), ("create", "cleanup_lost"), ("delete", "response_lost"),
        }
        if existing:
            fs.write_node(original, ctx)

        expected_version = 0
        if operation == "update":
            expected_version = fs.read_node(uri, ctx).metadata["version"]
            if failure != "response_lost":
                expected_version += 1
        incoming = replace(original, content="# Replacement", metadata={"_expected_version": expected_version})
        publication_path = target + fs.FILE_META if operation == "update" else target.rstrip("/")
        move, remove = client.mv, client.rm

        def lose_move(source, destination):
            result = move(source, destination)
            if destination == publication_path:
                raise AGFSClientError("publication response lost")
            return result

        def lose_remove(path, **kwargs):
            try:
                return remove(path, **kwargs)
            finally:
                lost = (
                    (operation == "delete" and path.rstrip("/") == target.rstrip("/"))
                    or (failure == "cleanup_lost" and (".demo.create-" in path or ".meta.update-" in path))
                    or (failure == "lock_release_lost" and path.endswith(".demo.update-lock"))
                )
                if lost:
                    raise AGFSClientError("removal response lost") from None

        if failure in {"cleanup_lost", "lock_release_lost"} or (operation, failure) == ("delete", "response_lost"):
            monkeypatch.setattr(client, "rm", lose_remove)
        elif failure == "response_lost":
            monkeypatch.setattr(client, "mv", lose_move)

        if failure == "rejected":
            error_type = NodeNotFoundError if operation == "delete" else ConcurrentModificationError
        elif failure == "response_lost":
            error_type = AGFSClientError
        else:
            error_type = AGFSWriteCompletionUnconfirmedError
        with pytest.raises(error_type):
            if operation == "delete":
                fs.delete_node(uri, ctx)
            else:
                fs.write_node(incoming, ctx)

        if operation == "delete":
            assert not fs.exists(uri, ctx)
        else:
            node = fs.read_node(uri, ctx)
            assert node.content == ("# Replacement" if failure == "response_lost" else "# Original")


@pytest.mark.parametrize("operation", ["create", "update", "delete", "durable_write"])
def test_identity_lock_lost_release_keeps_result_unconfirmed(native_agfs, monkeypatch, operation):
    from dataclasses import replace

    from pyagfs.exceptions import AGFSClientError

    from commit.write_receipts import WriteOutcomeUnknownError
    from core.errors import ConcurrentModificationError, NodeNotFoundError
    from fs.agfs_adapter.agfs_context_fs import AGFSWriteCompletionUnconfirmedError
    from service.api import MemoryWriteAPI
    from tests.unit.commit.test_memory_identity import memory
    from tests.unit.server.test_extraction_batch_recovery import NoModel

    address, _, _ = native_agfs
    directory = "ctx://acme/users/alice/memories/preferences"
    ctx = RequestContext("acme", "alice", "main", "session", "lock-test")
    uri = directory + "/demo"
    node = ContextNode(uri, "MEMORY", "preference", 0, "user:alice", "Demo", "Demo",
                       "Original", {"_expected_version": 0})
    client = AGFSClient(address)
    with client.session:
        client.session.trust_env = False
        fs = AGFSContextFS(client, mount_prefix="/local")
        if operation in {"create", "update"}:
            fs.write_node(node, ctx)
        remove = client.rm
        lost = []

        def lose_lock_release(path, **kwargs):
            result = remove(path, **kwargs)
            if path.endswith(".preferences.resource-mutation-lock"):
                lost.append(path)
                raise AGFSClientError("identity lock release response lost")
            return result

        monkeypatch.setattr(client, "rm", lose_lock_release)
        if operation == "durable_write":
            writer = MemoryWriteAPI(fs, NoModel(), directory_summary_enabled=False)
            candidate = replace(memory("demo", category="preference"), write_operation_id="durable-op")
            with pytest.raises(WriteOutcomeUnknownError) as caught:
                writer.write_memory(candidate, ctx)
            assert isinstance(caught.value.__cause__, AGFSWriteCompletionUnconfirmedError)
        else:
            with pytest.raises(AGFSWriteCompletionUnconfirmedError) as caught:
                if operation == "delete":
                    fs.delete_node(uri, ctx)
                else:
                    expected = 0 if operation == "create" else 99
                    with fs.memory_identity_lock(directory, ctx):
                        fs.write_node(replace(node, metadata={"_expected_version": expected}), ctx)
            cause = NodeNotFoundError if operation == "delete" else ConcurrentModificationError
            assert isinstance(caught.value.__cause__, cause)
        assert len(lost) == 1


@pytest.mark.parametrize("fault", ["publication_and_release", "release_owner_read"])
def test_durable_update_cannot_confirm_unacknowledged_lock_release(native_agfs, monkeypatch, fault):
    from pyagfs.exceptions import AGFSClientError

    from commit.write_receipts import WriteOutcomeUnknownError
    from fs.agfs_adapter.agfs_context_fs import AGFSWriteCompletionUnconfirmedError
    from service.api import MemoryWriteAPI
    from tests.unit.commit.test_memory_identity import memory
    from tests.unit.server.test_extraction_batch_recovery import NoModel

    address, _, _ = native_agfs
    ctx = RequestContext("acme", "alice", "main", "session", "lock-test")
    client = AGFSClient(address)
    with client.session:
        client.session.trust_env = False
        fs = AGFSContextFS(client, mount_prefix="/local")
        writer = MemoryWriteAPI(fs, NoModel(), directory_summary_enabled=False)
        uri = writer.write_memory(memory("demo", category="preference", content="Likes milk."), ctx)["target_uri"]
        version = fs.read_node(uri, ctx).metadata["version"]
        update = memory("demo", category="preference", content="Also likes coffee.", target_uri=uri,
                        expected_version=version, write_operation_id="durable-update")
        meta_path = fs._uri_to_agfs_path(uri) + fs.FILE_META
        move, remove, read = client.mv, client.rm, client.read
        published = False
        lost = []

        def lose_publication(source, destination):
            nonlocal published
            result = move(source, destination)
            if destination == meta_path and ".meta.update-" in source:
                published = True
                if fault == "publication_and_release":
                    lost.append("publication")
                    raise AGFSClientError("publication response lost")
            return result

        def lose_release(path, **kwargs):
            result = remove(path, **kwargs)
            if path.endswith(".update-lock"):
                lost.append("release")
                raise AGFSClientError("update lock release response lost")
            return result

        def lose_owner_read(path, **kwargs):
            if published and not lost and path.endswith(".update-lock/transaction.json"):
                lost.append("owner_read")
                raise AGFSClientError("update lock owner read response lost")
            return read(path, **kwargs)

        monkeypatch.setattr(client, "mv", lose_publication)
        if fault == "release_owner_read":
            monkeypatch.setattr(client, "read", lose_owner_read)
        else:
            monkeypatch.setattr(client, "rm", lose_release)
        with pytest.raises(WriteOutcomeUnknownError) as caught:
            writer.write_memory(update, ctx)

        assert lost == (["owner_read"] if fault == "release_owner_read" else ["publication", "release"])
        unconfirmed = caught.value.__cause__
        assert isinstance(unconfirmed, AGFSWriteCompletionUnconfirmedError)
        expected_message = "update lock owner read response lost" if fault == "release_owner_read" else "publication response lost"
        assert str(unconfirmed.__cause__) == expected_message
        assert fs.read_node(uri, ctx).metadata["version"] == version + 1


@pytest.mark.parametrize("staging_name", [".meta.update-", ".update-lock-"])
def test_malformed_cleanup_response_keeps_durable_update_unconfirmed(native_agfs, monkeypatch, staging_name):
    from commit.write_receipts import WriteOutcomeUnknownError
    from fs.agfs_adapter.agfs_context_fs import AGFSWriteCompletionUnconfirmedError
    from service.api import MemoryWriteAPI
    from tests.unit.commit.test_memory_identity import memory
    from tests.unit.server.test_extraction_batch_recovery import NoModel

    address, _, _ = native_agfs
    client, fs, ctx = _runtime(address, "cleanup-gateway")
    with client.session:
        writer = MemoryWriteAPI(fs, NoModel(), directory_summary_enabled=False)
        uri = writer.write_memory(memory("demo", category="preference", content="Likes milk."), ctx)["target_uri"]
        version = fs.read_node(uri, ctx).metadata["version"]
        update = memory("demo", category="preference", content="Also likes coffee.", target_uri=uri,
                        expected_version=version, write_operation_id="durable-update")
        delete = client.session.delete
        responses = []

        def gateway_delete(url, **kwargs):
            path = kwargs.get("params", {}).get("path", "")
            response = delete(url, **kwargs)
            if staging_name in path:
                responses.append("unconfirmed staging cleanup")
                # pyagfs expects a JSON object and raises AttributeError for this gateway response.
                response.status_code = 502
                response._content = b'["gateway unavailable"]'
            elif path.endswith(".update-lock"):
                responses.append(response.status_code)
            return response

        monkeypatch.setattr(client.session, "delete", gateway_delete)
        with pytest.raises(WriteOutcomeUnknownError) as caught:
            writer.write_memory(update, ctx)

        assert responses == ["unconfirmed staging cleanup", 200]
        unconfirmed = caught.value.__cause__
        assert isinstance(unconfirmed, AGFSWriteCompletionUnconfirmedError)
        assert isinstance(unconfirmed.__cause__, AttributeError)
        assert fs.read_node(uri, ctx).metadata["version"] == version + 1


@pytest.mark.parametrize("entrypoint", ["http", "mcp"])
@pytest.mark.parametrize("stage", ["acquire", "final_ownership_check", "final_ownership_read", "release"])
def test_session_lock_uncertainty_reports_acknowledged_write(native_agfs, monkeypatch, entrypoint, stage):
    from threading import get_ident

    from pyagfs.exceptions import AGFSClientError

    import server.app as app_module
    from core.write_contract import OUTCOMES_KEY
    from fs.agfs_adapter.agfs_context_fs import _ResourceMutationLease
    from server.mcp_tools import write_memory
    from tests.unit.server.test_extraction_batch_recovery import setup_service

    address, _, _ = native_agfs
    client, fs, ctx = _runtime(address, "write-receipt")
    with client.session:
        service, _, manager = setup_service(fs, ctx)
        manager._get_context_fs = lambda: fs
        service._cfg.after_turn_threshold = 100000
        monkeypatch.setattr(service, "_flush_session_tool_usage_async", lambda *args: None)
        monkeypatch.setattr(app_module, "_get_service", lambda: service)
        monkeypatch.setattr(app_module, "_build_authenticated_context", lambda params: ctx)
        remove = client.rm
        mkdir = client.mkdir
        save = manager.save_session_state
        read = client.read
        acknowledged = False
        request_thread = get_ident()
        ensure_owned = _ResourceMutationLease.ensure_owned
        checking_final_owner = False
        released = []
        lost = []

        def record_acknowledgement(session_id, request_ctx):
            nonlocal acknowledged
            saved = save(session_id, request_ctx)
            outcomes = manager.get_or_create(session_id, request_ctx).runtime_extensions.get(OUTCOMES_KEY, {})
            if saved and not acknowledged and "probe" in outcomes.get("entries", {}):
                acknowledged = True
                if stage == "final_ownership_check":
                    lease, _ = fs.active_session_recovery()
                    lease._lost.set()
                    lost.append("final ownership check")
            return saved

        def ensure_final_owner(lease):
            nonlocal checking_final_owner
            if (get_ident() != request_thread or not acknowledged or lost
                    or lease._fs is not fs or not lease.lock_path.endswith(".state.json.resource-mutation-lock")):
                return ensure_owned(lease)
            checking_final_owner = True
            try:
                return ensure_owned(lease)
            finally:
                checking_final_owner = False
                assert lost == [lease.lock_path + "/transaction.json"]

        def lose_final_read(path, **kwargs):
            if checking_final_owner and get_ident() == request_thread and not lost:
                lost.append(path)
                raise AGFSClientError("ownership read response lost")
            return read(path, **kwargs)

        def lose_candidate_creation(path):
            result = mkdir(path)
            if ".state.json.resource-mutation-lock-" in path:
                lost.append(path)
                raise AGFSClientError("session lock staging response lost")
            return result

        def lose_release(path, **kwargs):
            result = remove(path, **kwargs)
            if path.endswith(".state.json.resource-mutation-lock"):
                released.append(path)
                if stage == "release":
                    lost.append(path)
                    raise AGFSClientError("session lock release response lost")
            return result

        if stage == "acquire":
            monkeypatch.setattr(client, "mkdir", lose_candidate_creation)
        elif stage in {"final_ownership_check", "final_ownership_read"}:
            monkeypatch.setattr(manager, "save_session_state", record_acknowledgement)
            if stage == "final_ownership_read":
                monkeypatch.setattr(_ResourceMutationLease, "ensure_owned", ensure_final_owner)
                monkeypatch.setattr(client, "read", lose_final_read)
                monkeypatch.setattr(client, "rm", lose_release)
        else:
            monkeypatch.setattr(client, "rm", lose_release)
        http = app_module.app.test_client()
        if entrypoint == "http":
            response = http.post("/api/v1/after_turn", json={
                "sessionId": ctx.session_id, "clientRequestId": "probe", "wait": True,
                "messages": [{"id": "m1", "role": "user", "content": "The request was buffered."}],
            })
            assert response.status_code == 409
            receipt = response.json
        else:
            receipt = write_memory(service, text="The request was buffered.", session_id=ctx.session_id,
                                   client_request_id="probe", wait=True, request_context=ctx)
        assert lost
        if stage == "final_ownership_read":
            assert len(lost) == len(released) == 1
        observed = http.get(f"/api/v1/sessions/{ctx.session_id}/write-requests/probe")
        accepted = stage != "acquire"
        assert observed.json["request_status"] == ("ACCEPTED" if accepted else "UNKNOWN")
        assert receipt["request_status"] == "NEEDS_CONFIRMATION"
        assert receipt["accepted"] is observed.json["accepted"] is accepted
        assert receipt["source_status"] == observed.json["source_status"]
        assert receipt["retryable"] is False and receipt["retry_action"] == "manual_review"
        assert receipt["error_detail"]["code"] == "WRITE_CONFIRMATION_REQUIRED"
