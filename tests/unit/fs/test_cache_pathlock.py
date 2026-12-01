"""Cache lock selection and fail-closed behavior without a native dependency."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from fs.agfs_adapter.pathlock import CachePathLocks, configure_pathlock


@pytest.mark.parametrize("backend", [None, "filesystem", "other", ""])
def test_non_cache_never_probes_or_loads_library(backend):
    client = Mock()
    assert configure_pathlock(client, SimpleNamespace(pathlock_backend=backend)) is client
    assert not client.mock_calls
    assert "_pathlock_backend" not in vars(client)


def test_cache_requires_live_server_capability():
    client = Mock()
    client.api_base, client.timeout = "http://agfs/api/v1", 3
    client.session.post.side_effect = OSError("unavailable")
    with pytest.raises(OSError):
        configure_pathlock(client, SimpleNamespace(pathlock_backend="cache"))
    assert "_pathlock_backend" not in vars(client)


def test_ownership_error_never_becomes_conflict_or_success():
    client = Mock()
    client.api_base, client.timeout = "http://agfs/api/v1", 3
    client.session.post.return_value.json.return_value = {
        "status": "ready",
        "lease_ms": 1000,
        "contract": "ogmemory.pathlock.exact.v1",
    }
    backend = CachePathLocks(client)
    client.session.post.side_effect = TimeoutError("unknown outcome")
    with pytest.raises(TimeoutError):
        backend.execute("acquire", "acme", "/local/accounts/acme/a", "a" * 32)


def test_inherited_client_rejected(monkeypatch):
    client = Mock()
    client.api_base, client.timeout = "http://agfs/api/v1", 3
    client.session.post.return_value.json.return_value = {
        "status": "ready",
        "lease_ms": 1000,
        "contract": "ogmemory.pathlock.exact.v1",
    }
    backend = CachePathLocks(client)
    monkeypatch.setattr("fs.agfs_adapter.pathlock.os.getpid", lambda: backend.pid + 1)
    with pytest.raises(RuntimeError, match="fork"):
        backend.execute("probe")


def test_recovery_cleanup_failure_never_activates_new_owner():
    from pyagfs.exceptions import AGFSClientError

    backend = CachePathLocks.__new__(CachePathLocks)
    backend.lease_ms = 1000
    backend.client = SimpleNamespace(api_base="test://cleanup")
    old = "a" * 32
    backend.execute = Mock(return_value={"status": "pending", "retired": [old]})

    def remove(path, **kwargs):
        if path == "old-publication":
            raise AGFSClientError("permission denied")

    fs = SimpleNamespace(
        _mount_prefix="/local",
        _uri_to_agfs_path=lambda _: "/local/accounts/acme/node/",
        _resource_mutation_lock_path=lambda _: "/local/accounts/acme/.node.resource-mutation-lock",
        _revoke_resource_mutation_sources=lambda *_: remove("old-publication"),
        _client=SimpleNamespace(rm=remove),
        _is_not_found_error=lambda error: "not found" in str(error),
    )
    with pytest.raises(AGFSClientError, match="permission denied"):
        with backend.acquire(fs, "uri", SimpleNamespace(account_id="acme"), 1):
            pytest.fail("must not enter business code")
    assert [call.args[0] for call in backend.execute.call_args_list] == ["acquire"]


@pytest.mark.parametrize("source", ["publication", "staging"])
@pytest.mark.parametrize("failure", ["http500", "redirect404", "unknown", "forbidden", "http404", "native404"])
def test_recovery_only_ignores_confirmed_missing_sources(lease_stack, source, failure):
    import requests
    from pyagfs.exceptions import AGFSClientError

    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
    from fs.agfs_adapter.client import NativeAGFSHTTPError

    backend, fs, ctx = lease_stack
    old = "a" * 32
    real_fs = AGFSContextFS.__new__(AGFSContextFS)
    real_fs._client = fs._client
    fs._revoke_resource_mutation_sources = real_fs._revoke_resource_mutation_sources
    node = fs._uri_to_agfs_path("uri")
    target = (real_fs._resource_mutation_publish_paths(node, old)[0] if source == "publication"
              else fs._resource_mutation_lock_path(node) + "-" + old)
    if failure == "native404":
        error = NativeAGFSHTTPError("not found", status_code=404)
    elif failure == "unknown":
        error = AGFSClientError("storage not found; completion unknown")
    else:
        response = requests.Response()
        response.status_code = {"http500": 500, "redirect404": 404, "forbidden": 403, "http404": 404}[failure]
        if failure == "redirect404":
            response.history = [requests.Response()]
        error = AGFSClientError("storage not found")
        error.__context__ = requests.HTTPError("storage not found", response=response)

    def remove(path, **kwargs):
        if path == target:
            raise error

    fs._client.rm.side_effect = remove
    execute = backend.execute.side_effect
    backend.execute.side_effect = lambda op, *args: (
        {"status": "pending", "retired": [old]} if op == "acquire" else execute(op, *args)
    )
    if failure in {"http404", "native404"}:
        with backend.acquire(fs, "uri", ctx, 0):
            pass
    else:
        with pytest.raises(AGFSClientError):
            with backend.acquire(fs, "uri", ctx, 0):
                pytest.fail("unconfirmed revocation must not reach business code")
        assert "activate" not in [call.args[0] for call in backend.execute.call_args_list]


@pytest.fixture
def lease_stack():
    backend = CachePathLocks.__new__(CachePathLocks)
    backend.lease_ms = 60000
    backend.client = SimpleNamespace(api_base="test://leases")
    backend.refresh_many = lambda scope, leases, **kwargs: [
        backend.execute("refresh", scope, lease["path"], lease["owner"])["status"] for lease in leases
    ]
    statuses = {"acquire": "pending", "activate": "acquired", "owned": "acquired",
                "refresh": "acquired", "release": "released"}
    backend.execute = Mock(side_effect=lambda op, *args: {"status": statuses[op]})
    fs = SimpleNamespace(
        _mount_prefix="/local",
        _uri_to_agfs_path=lambda _: "/local/accounts/acme/node/",
        _resource_mutation_lock_path=lambda _: "/local/accounts/acme/.node.resource-mutation-lock",
        _revoke_resource_mutation_sources=Mock(),
        _mkdir_p=Mock(), _write_resource_mutation_marker=Mock(), _client=SimpleNamespace(rm=Mock()),
        _is_not_found_error=lambda error: "not found" in str(error),
    )
    return backend, fs, SimpleNamespace(account_id="acme")


def test_zero_timeout_attempts_once_and_succeeds(lease_stack):
    backend, fs, ctx = lease_stack
    with backend.acquire(fs, "uri", ctx, 0) as lease:
        lease.ensure_owned()
    assert sum(call.args[0] == "acquire" for call in backend.execute.call_args_list) == 1


def test_zero_timeout_conflict_is_timeout_not_validation_error(lease_stack):
    backend, fs, ctx = lease_stack
    backend.execute = Mock(return_value={"status": "conflict"})
    with pytest.raises(TimeoutError):
        with backend.acquire(fs, "uri", ctx, 0):
            pytest.fail("conflicting owner cannot enter")
    backend.execute.assert_called_once()


@pytest.mark.parametrize("timeout", [-1, float("nan"), float("inf")])
def test_invalid_timeouts_never_reach_authority(lease_stack, timeout):
    backend, fs, ctx = lease_stack
    with pytest.raises(ValueError):
        with backend.acquire(fs, "uri", ctx, timeout):
            pass
    backend.execute.assert_not_called()


@pytest.fixture
def advance_pending_renewal(monkeypatch):
    from fs.agfs_adapter import pathlock, pathlock_renewal

    clock = SimpleNamespace(now=100.0)
    fake_time = SimpleNamespace(monotonic=lambda: clock.now)
    scheduler = pathlock_renewal._Renewals()
    monkeypatch.setattr(pathlock, "time", fake_time)
    monkeypatch.setattr(pathlock_renewal, "time", fake_time)
    monkeypatch.setattr(pathlock_renewal, "renewals", scheduler)

    def advance(backend):
        # Called by recovery after acquire has registered the pending owner.
        # Advance to its first due time without consuming its valid lease.
        with scheduler.condition:
            item, = (entry for entry in scheduler.entries.values() if entry.backend is backend)
            clock.now = item.due
            assert clock.now < item.expires
            scheduler.condition.notify_all()
        return item

    yield advance
    for worker in list(scheduler.workers.values()):
        worker.join(5)
    assert not scheduler.entries and not scheduler.workers and not scheduler.inflight


def test_pending_lease_renews_before_recovery_finishes(lease_stack, advance_pending_renewal):
    from threading import Event

    backend, fs, ctx = lease_stack
    renewed = Event()
    execute = backend.execute.side_effect

    def operation(op, *args):
        if op == "refresh":
            renewed.set()
            return {"status": "pending"}
        return execute(op, *args)

    backend.execute.side_effect = operation
    def wait_for_renewal(_):
        item = advance_pending_renewal(backend)
        assert renewed.wait(5)
        assert item.idle.wait(5)
        assert not item.lost.is_set()

    fs._mkdir_p.side_effect = wait_for_renewal
    with backend.acquire(fs, "uri", ctx, 0):
        pass
    operations = [call.args[0] for call in backend.execute.call_args_list]
    assert operations.index("refresh") < operations.index("activate")


def test_recovery_renewal_failure_never_activates(lease_stack, advance_pending_renewal):
    from threading import Event

    backend, fs, ctx = lease_stack
    failed = Event()
    execute = backend.execute.side_effect

    def operation(op, *args):
        if op == "refresh":
            failed.set()
            raise OSError("unknown renewal outcome")
        return execute(op, *args)

    backend.execute.side_effect = operation
    def wait_for_lost(_):
        item = advance_pending_renewal(backend)
        assert failed.wait(5) and item.lost.wait(5)
        assert item.idle.wait(5)

    fs._mkdir_p.side_effect = wait_for_lost
    with pytest.raises(RuntimeError, match="lost"):
        with backend.acquire(fs, "uri", ctx, 0):
            pytest.fail("recovery with failed renewal cannot enter")
    assert "activate" not in [call.args[0] for call in backend.execute.call_args_list]


@pytest.mark.parametrize("business_error", [False, True])
def test_finalization_failure_preserves_business_outcome(lease_stack, business_error, caplog):
    backend, fs, ctx = lease_stack
    execute = backend.execute.side_effect

    def operation(op, *args):
        if op == "release":
            raise OSError("release unavailable")
        return execute(op, *args)

    backend.execute.side_effect = operation
    committed = []

    def business():
        with backend.acquire(fs, "uri", ctx, 0):
            if business_error:
                raise LookupError("original business failure")
            committed.append(True)

    if business_error:
        with pytest.raises(LookupError, match="original business failure"):
            business()
    else:
        business()
        assert committed == [True]
    assert "Failed to finalize" in caplog.text


def test_staging_cleanup_failure_retains_authority_record(lease_stack):
    backend, fs, ctx = lease_stack
    fs._client.rm.side_effect = OSError("cleanup unavailable")
    with backend.acquire(fs, "uri", ctx, 0):
        pass
    assert "release" not in [call.args[0] for call in backend.execute.call_args_list]


def test_lost_owner_at_exit_is_still_an_error(lease_stack):
    from core.errors import WriteCompletionUnconfirmedError

    backend, fs, ctx = lease_stack
    execute = backend.execute.side_effect
    lost = False

    def operation(op, *args):
        return {"status": "lost"} if op == "owned" and lost else execute(op, *args)

    backend.execute.side_effect = operation
    with pytest.raises(WriteCompletionUnconfirmedError, match="lost"):
        with backend.acquire(fs, "uri", ctx, 0):
            lost = True


@pytest.mark.parametrize("already_unconfirmed", [False, True])
def test_cache_ownership_failure_requires_write_confirmation(lease_stack, already_unconfirmed):
    from core.errors import WriteCompletionUnconfirmedError

    backend, fs, ctx = lease_stack
    error = (WriteCompletionUnconfirmedError("unknown owner") if already_unconfirmed
             else OSError("ownership response lost"))
    execute = backend.execute.side_effect

    def operation(op, *args):
        if op == "owned":
            raise error
        return execute(op, *args)

    backend.execute.side_effect = operation
    with pytest.raises(WriteCompletionUnconfirmedError) as caught:
        with backend.acquire(fs, "uri", ctx, 0):
            pytest.fail("unconfirmed owner cannot enter business code")
    if already_unconfirmed:
        assert caught.value is error
    else:
        assert caught.value.__cause__ is error


@pytest.mark.parametrize("missing", [False, True])
def test_native_pathlock_signature_is_declared_even_when_disabled(tmp_path, monkeypatch, missing):
    import ctypes

    from fs.agfs_adapter import client as clients

    library = Mock()
    if missing:
        del library.AGFS_PathLock
    monkeypatch.setattr(clients.c, "CDLL", lambda _: library)
    config = tmp_path / "disabled.yaml"
    config.write_text("plugins: {}\n")
    client = clients.NativeAGFSClient(tmp_path / "library.so", config)
    if missing:
        from pyagfs.exceptions import AGFSClientError

        with pytest.raises(AGFSClientError, match="lacks cache pathlock support"):
            client.pathlock_execute({"op": "probe"})
    else:
        assert library.AGFS_PathLock.argtypes == [ctypes.c_int64, ctypes.c_char_p]
        assert library.AGFS_PathLock.restype is ctypes.c_void_p
    library.AGFS_ConfigureCache.assert_not_called()


def test_publication_revocation_removes_only_owner_sources():
    from pyagfs.exceptions import AGFSClientError

    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
    from fs.agfs_adapter.client import NativeAGFSHTTPError

    node, owner = "/local/accounts/acme/node/", "a" * 32
    removed = []
    fs = SimpleNamespace(
        _mount_prefix="/local",
        _resource_mutation_publish_paths=lambda *args: AGFSContextFS._resource_mutation_publish_paths(fs, *args),
        DIR_OUTBOX=".outbox", _is_not_found_error=lambda exc: "not found" in str(exc),
    )
    paths = fs._resource_mutation_publish_paths(node, owner)

    def remove(path, recursive):
        removed.append((path, recursive))
        if path == paths[1]:
            raise NativeAGFSHTTPError("not found", status_code=404)

    fs._client = SimpleNamespace(rm=remove)
    AGFSContextFS._revoke_resource_mutation_sources(fs, node, owner)
    assert removed == [(path, i == 0) for i, path in enumerate(paths)]
    assert all(owner in path for path, _ in removed)

    def fail(path, recursive):
        raise AGFSClientError("permission denied")

    fs._client.rm = fail
    with pytest.raises(AGFSClientError, match="permission denied"):
        AGFSContextFS._revoke_resource_mutation_sources(fs, node, owner)


def test_unrenewable_locator_is_rejected_before_acquisition(lease_stack):
    backend, fs, ctx = lease_stack
    prefix = "/local/" + "\n" * 3900
    fs._mount_prefix = prefix
    fs._uri_to_agfs_path = lambda _: prefix + "/accounts/acme/node/"
    with pytest.raises(ValueError, match="byte budget"):
        with backend.acquire(fs, "uri", ctx, 0):
            pytest.fail("unrenewable lock entered business code")
    backend.execute.assert_not_called()
    fs._client.rm.assert_not_called()


def test_all_lifecycle_calls_and_renewal_share_one_locator(lease_stack, monkeypatch):
    from fs.agfs_adapter import pathlock_renewal

    backend, fs, ctx = lease_stack
    prefix = "/local/accounts/archive"
    fs._mount_prefix = prefix
    fs._uri_to_agfs_path = lambda _: prefix + "/accounts/acme/node/"
    registration = Mock(wraps=pathlock_renewal.renewals.add)
    monkeypatch.setattr(pathlock_renewal.renewals, "add", registration)
    with backend.acquire(fs, "uri", ctx, 0) as lease:
        lease.ensure_owned()
    expected = (ctx.account_id, prefix + "/accounts/acme/node", lease.owner_token, prefix)
    assert {call.args[0] for call in backend.execute.call_args_list} == {"acquire", "activate", "owned", "release"}
    assert all(call.args[1:] == expected for call in backend.execute.call_args_list)
    fields = registration.call_args.kwargs
    assert tuple(fields[name] for name in ("scope", "path", "owner", "mount_prefix")) == expected


def test_native_entry_uses_shared_utf8_encoder_and_rejects_oversized_requests():
    import json

    from fs.agfs_adapter.client import NativeAGFSClient

    client = NativeAGFSClient.__new__(NativeAGFSClient)
    client.lib = SimpleNamespace(AGFS_PathLock=Mock())
    client._json = Mock(return_value={"status": "acquired"})
    request = {"op": "owned", "path": "/local/😀/accounts/acme/node"}
    assert client.pathlock_execute(request) == {"status": "acquired"}
    body = client._json.call_args.args[1]
    assert "😀".encode() in body and json.loads(body) == request
    client._json.reset_mock()
    with pytest.raises(ValueError, match="byte budget"):
        client.pathlock_execute({"path": "\x01" * 4000})
    client._json.assert_not_called()
