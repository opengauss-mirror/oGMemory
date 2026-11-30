"""Batch renewal isolation, bounded requests, lifecycle, and failure semantics."""

import json
import os
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from fs.agfs_adapter.pathlock import CachePathLocks
from fs.agfs_adapter.pathlock_renewal import _Renewal, _Renewals


def entry(backend, scope, index, path=None):
    return _Renewal(backend, scope, path or f"/local/accounts/{scope}/node-{index}",
                    f"{index:032x}", Event(), 0)


def test_twenty_paths_from_distinct_clients_share_one_scope_batch():
    renewed = Event()
    calls = []

    def refresh(scope, leases):
        calls.append((scope, leases))
        renewed.set()
        return ["acquired"] * len(leases)

    scheduler = _Renewals()
    entries = [entry(SimpleNamespace(client=SimpleNamespace(api_base="test://agfs"),
                                    lease_ms=60000, refresh_many=refresh), "acme", i)
               for i in range(20)]
    try:
        # Publish all owners before the first scheduling pass.
        with scheduler.condition:
            for item in entries:
                added = scheduler.add(item.backend, item.scope, item.path, item.owner, item.lost)
                added.due = 0
                entries[int(item.owner, 16)] = added
        assert renewed.wait(2)
    finally:
        for item in entries:
            scheduler.remove(item)
    assert len(calls) == 1
    assert calls[0][0] == "acme" and len(calls[0][1]) == 20
    assert len({lease["owner"] for lease in calls[0][1]}) == 20
    assert not any(item.lost.is_set() for item in entries)
    for worker in list(scheduler.workers.values()):
        worker.join(2)
    assert not scheduler.workers and not scheduler.entries


def test_failed_scope_and_mixed_outcomes_do_not_block_other_scopes():
    scheduler = _Renewals()
    finished = Event()

    def refresh(scope, leases):
        if scope == "broken":
            raise OSError("scope unavailable")
        finished.set()
        return ["pending", "lost", "error"]

    backend = SimpleNamespace(client=SimpleNamespace(api_base="test://agfs"),
                              lease_ms=60000, refresh_many=refresh)
    entries = []
    try:
        with scheduler.condition:
            for i, scope in enumerate(["broken", "healthy", "healthy", "healthy"]):
                item = scheduler.add(backend, scope, f"/local/accounts/{scope}/node-{i}", f"{i:032x}", Event())
                item.due = 0
                entries.append(item)
        assert finished.wait(2)
    finally:
        for item in entries:
            scheduler.remove(item)
    assert [item.lost.is_set() for item in entries] == [True, False, True, True]


def test_batches_bound_count_and_encoded_http_body():
    backend = SimpleNamespace(client=SimpleNamespace(api_base="test://agfs"), lease_ms=60000)
    short = [entry(backend, "acme", i) for i in range(130)]
    assert [len(batch) for batch in _Renewals.batches(short)] == [64, 64, 2]
    long = [entry(backend, "租户", i, "/local/accounts/租户/" + "界" * 1200 + str(i)) for i in range(8)]
    batches = list(_Renewals.batches(long))
    assert len(batches) > 1
    for batch in batches:
        backend = CachePathLocks.__new__(CachePathLocks)
        backend.client = Mock(api_base="http://test/api/v1", timeout=3)
        backend.pid = os.getpid()
        backend.lease_ms = 60000
        backend.client.session.post.return_value.json.return_value = {
            "contract": "ogmemory.pathlock.refresh_batch.v1", "status": "refreshed",
            "lease_ms": 60000, "statuses": ["acquired"] * len(batch),
        }
        backend.refresh_many(batch[0].scope, [{"path": item.path, "owner": item.owner} for item in batch])
        sent = backend.client.session.post.call_args.kwargs
        assert sent["headers"]["Content-Type"] == "application/json"
        assert len(sent["data"]) <= 15000
        assert len(json.loads(sent["data"])["leases"]) == len(batch)
    assert sum(map(len, batches)) == len(long)


def test_authorities_never_share_batch():
    scheduler = _Renewals()
    entries, calls = [], []
    finished = Event()

    def refresh(authority):
        def run(scope, leases):
            calls.append((authority, len(leases)))
            if len(calls) == 2:
                finished.set()
            return ["acquired"] * len(leases)
        return run

    try:
        with scheduler.condition:
            for i, authority in enumerate(["http://one", "http://two"]):
                backend = SimpleNamespace(client=SimpleNamespace(api_base=authority), lease_ms=60000,
                                          refresh_many=refresh(authority))
                item = scheduler.add(backend, "acme", f"/local/accounts/acme/{i}", f"{i:032x}", Event())
                item.due = 0
                entries.append(item)
        assert finished.wait(2)
    finally:
        for item in entries:
            scheduler.remove(item)
    assert sorted(calls) == [("http://one", 1), ("http://two", 1)]


@pytest.mark.parametrize("statuses", [[], ["acquired", "extra"], ["unknown"], [None]])
def test_malformed_batch_response_is_never_success(statuses):
    backend = CachePathLocks.__new__(CachePathLocks)
    backend.lease_ms = 1000
    backend._request = Mock(return_value={"contract": "ogmemory.pathlock.refresh_batch.v1",
                                         "status": "refreshed", "lease_ms": 1000, "statuses": statuses})
    with pytest.raises(RuntimeError):
        backend.refresh_many("acme", [{"path": "/local/accounts/acme/a", "owner": "a" * 32}])


def test_slow_authority_does_not_hold_up_other_authorities():
    scheduler = _Renewals()
    blocked, resume, healthy = Event(), Event(), Event()
    entries = []

    def slow(scope, leases):
        blocked.set()
        assert resume.wait(3)
        return ["acquired"]

    def fast(scope, leases):
        healthy.set()
        return ["pending"]

    try:
        with scheduler.condition:
            for i, refresh in enumerate([slow, fast]):
                backend = SimpleNamespace(client=SimpleNamespace(api_base=f"http://authority-{i}"),
                                          lease_ms=60000, refresh_many=refresh)
                item = scheduler.add(backend, "acme", f"/local/accounts/acme/{i}", f"{i:032x}", Event())
                item.due = 0
                entries.append(item)
        assert blocked.wait(2) and healthy.wait(2)
    finally:
        resume.set()
        for item in entries:
            scheduler.remove(item)
    assert not any(item.lost.is_set() for item in entries)


def test_removal_waits_for_inflight_batch_before_client_can_close():
    from concurrent.futures import ThreadPoolExecutor

    scheduler = _Renewals()
    entered, finish, removing = Event(), Event(), Event()

    def refresh(scope, leases):
        entered.set()
        assert finish.wait(3)
        return ["acquired"]

    backend = SimpleNamespace(client=SimpleNamespace(api_base="http://inflight"),
                              lease_ms=60000, refresh_many=refresh)
    with scheduler.condition:
        item = scheduler.add(backend, "acme", "/local/accounts/acme/node", "a" * 32, Event())
        item.due = 0
    assert entered.wait(2)

    def remove():
        removing.set()
        scheduler.remove(item)

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(remove)
            try:
                assert removing.wait(2)
                assert not task.done()
            finally:
                finish.set()
            task.result(2)
    finally:
        finish.set()
        scheduler.remove(item)


def test_expired_and_successor_owners_of_one_path_are_split():
    backend = SimpleNamespace(client=SimpleNamespace(api_base="test://agfs"), lease_ms=60000)
    entries = [entry(backend, "acme", 1, "/local/accounts/acme/a"),
               entry(backend, "acme", 2, "/local/accounts/acme/b"),
               entry(backend, "acme", 3, "/local/accounts/acme/a"),
               entry(backend, "acme", 4, "/local/accounts/acme/c")]
    batches = list(_Renewals.batches(entries))
    assert [len(batch) for batch in batches] == [2, 2]
    assert [item.owner for batch in batches for item in batch] == [item.owner for item in entries]
    assert all(len({item.path for item in batch}) == len(batch) for batch in batches)
