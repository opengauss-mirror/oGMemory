"""Batch renewal isolation, bounded requests, lifecycle, and failure semantics."""

import json
import os
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from fs.agfs_adapter.pathlock import CachePathLocks
from fs.agfs_adapter.pathlock_renewal import _Renewal, _Renewals
from fs.agfs_adapter.pathlock_request import lease_request


def entry(backend, scope, index, path=None):
    return _Renewal(backend, scope, path or f"/local/accounts/{scope}/node-{index}",
                    f"{index:032x}", Event(), 0)


def test_twenty_paths_from_distinct_clients_share_one_scope_batch():
    renewed = Event()
    calls = []

    def refresh(scope, leases, **kwargs):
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

    def refresh(scope, leases, **kwargs):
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
        backend.refresh_many(batch[0].scope, [lease_request(item) for item in batch])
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
        def run(scope, leases, **kwargs):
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

    def slow(scope, leases, **kwargs):
        blocked.set()
        assert resume.wait(10)
        return ["acquired"]

    def fast(scope, leases, **kwargs):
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


def test_removal_waits_for_inflight_batch_before_client_can_close(renewal_clock, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    scheduler = _Renewals()
    entered, finish, removing = Event(), Event(), Event()

    def refresh(scope, leases, **kwargs):
        entered.set()
        assert finish.wait(10)
        return ["acquired"]

    backend = SimpleNamespace(client=SimpleNamespace(api_base="http://inflight"),
                              lease_ms=60000, refresh_many=refresh)
    with scheduler.condition:
        item = scheduler.add(backend, "acme", "/local/accounts/acme/node", "a" * 32, Event())
        item.due = 0
    assert entered.wait(5)

    wait = item.idle.wait

    def observed_wait(timeout=None):
        removing.set()
        return wait(timeout)

    monkeypatch.setattr(item.idle, "wait", observed_wait)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(scheduler.remove, item)
            try:
                assert removing.wait(5)
                assert not finish.is_set() and not item.idle.is_set()
                assert not task.done()
            finally:
                finish.set()
            task.result(timeout=5)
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


def test_slow_scope_cannot_delay_healthy_scope_past_lease_window(renewal_clock):

    scheduler = _Renewals()
    blocked, resume, healthy = Event(), Event(), Event()
    calls, entries = [], []

    def refresh(scope, leases, *, deadline, **kwargs):
        calls.append((scope, renewal_clock.now, deadline))
        if scope == "slow":
            blocked.set()
            assert resume.wait(10)
        else:
            assert blocked.wait(5)
            assert not resume.is_set()
            healthy.set()
        return ["acquired"] * len(leases)

    backend = SimpleNamespace(client=SimpleNamespace(api_base="http://shared"),
                              lease_ms=1000, refresh_many=refresh)
    try:
        with scheduler.condition:
            for i, scope in enumerate(["slow", "healthy"]):
                item = scheduler.add(backend, scope, f"/local/accounts/{scope}/{i}", f"{i:032x}", Event())
                item.due = 0
                entries.append(item)
        assert blocked.wait(2)
        # The first scope remains stuck while the second receives a full window.
        assert healthy.wait(5)
        assert not resume.is_set()
        assert not entries[1].lost.is_set()
        for scope, when, deadline in calls:
            assert deadline - when == pytest.approx(1 / 3)
    finally:
        resume.set()
        for item in entries:
            scheduler.remove(item)


def test_bounded_dispatch_has_no_unbounded_queue_and_skips_expired_work(renewal_clock):

    from fs.agfs_adapter.pathlock_renewal import MAX_INFLIGHT_BATCHES

    scheduler = _Renewals()
    resume, full = Event(), Event()
    entries, calls = [], []

    def refresh(scope, leases, *, deadline, **kwargs):
        with scheduler.condition:
            calls.append(scope)
            if len(calls) == MAX_INFLIGHT_BATCHES:
                full.set()
        assert resume.wait(10)
        return ["acquired"]

    backend = SimpleNamespace(client=SimpleNamespace(api_base="http://bounded"),
                              lease_ms=1000, refresh_many=refresh)
    try:
        with scheduler.condition:
            for i in range(MAX_INFLIGHT_BATCHES + 3):
                scope = f"account-{i}"
                item = scheduler.add(backend, scope, f"/local/accounts/{scope}/a", f"{i:032x}", Event())
                item.due = 0
                entries.append(item)
        assert full.wait(2)
        assert len(calls) == MAX_INFLIGHT_BATCHES
        # Even a provider ignoring its deadline cannot create more in-flight
        # calls. Queued owners expire locally and must never reach the provider.
        with scheduler.condition:
            renewal_clock.now = 101
            scheduler.condition.notify_all()
        for item in entries:
            assert item.lost.wait(2)
        assert len(calls) == MAX_INFLIGHT_BATCHES
        resume.set()
    finally:
        resume.set()
        for item in entries:
            scheduler.remove(item)
    assert all(item.lost.is_set() for item in entries)
    assert len(calls) == MAX_INFLIGHT_BATCHES


def test_late_success_cannot_resurrect_local_ownership(renewal_clock):
    scheduler = _Renewals()
    entered, resume = Event(), Event()

    def refresh(scope, leases, *, deadline, **kwargs):
        entered.set()
        assert resume.wait(10)
        return ["acquired"]

    backend = SimpleNamespace(client=SimpleNamespace(api_base="http://late"),
                              lease_ms=1000, refresh_many=refresh)
    with scheduler.condition:
        item = scheduler.add(backend, "acme", "/local/accounts/acme/a", "a" * 32, Event())
        item.due = 0
    try:
        assert entered.wait(2)
        with scheduler.condition:
            renewal_clock.now = 101
            scheduler.condition.notify_all()
        assert item.lost.wait(2)
        resume.set()
    finally:
        resume.set()
        scheduler.remove(item)
    assert item.lost.is_set() and item.owner not in scheduler.entries


def test_scheduler_budgets_the_exact_body_it_sends(monkeypatch):
    from fs.agfs_adapter import pathlock_renewal

    scheduler = _Renewals()
    sent, lock = Event(), Lock()
    bodies, sent_owners = [], set()
    owners = [f"{i:032x}" for i in range(8)]
    expected_owners = set(owners)
    backend = CachePathLocks.__new__(CachePathLocks)
    backend.client = Mock(api_base="http://wire/api/v1", timeout=30)
    backend.pid, backend.lease_ms = os.getpid(), 60000
    # An added lease field must be seen by batching, dispatch and the test.
    monkeypatch.setattr(pathlock_renewal, "lease_request",
                        lambda item: dict(lease_request(item), padding="界" * 700))

    def post(url, **kwargs):
        body = kwargs["data"]
        request = json.loads(body)
        with lock:
            bodies.append((body, request))
            sent_owners.update(lease["owner"] for lease in request["leases"])
            if expected_owners <= sent_owners:
                sent.set()
        response = Mock()
        response.json.return_value = {"contract": "ogmemory.pathlock.refresh_batch.v1",
                                      "status": "refreshed", "lease_ms": 60000,
                                      "statuses": ["acquired"] * len(request["leases"])}
        return response

    backend.client.session.post.side_effect = post
    entries = []
    try:
        with scheduler.condition:
            for i, owner in enumerate(owners):
                item = scheduler.add(backend, "acme", f"/local/accounts/acme/{i}", owner, Event(),
                                     mount_prefix="/local/" + "界" * 900)
                item.due = 0
                entries.append(item)
        assert sent.wait(3)
    finally:
        for item in entries:
            scheduler.remove(item)
    assert len(bodies) > 1 and sent_owners == expected_owners
    for body, request in bodies:
        assert len(body) <= 15000
        assert request["mount_prefix"] == "/local/" + "界" * 900
        assert all(lease["padding"] == "界" * 700 for lease in request["leases"])
    assert not any(item.lost.is_set() for item in entries)


def test_refresh_transport_uses_lease_budget_for_http_and_native(renewal_clock, monkeypatch):
    from fs.agfs_adapter import pathlock

    monkeypatch.setattr(pathlock, "time", SimpleNamespace(monotonic=lambda: renewal_clock.now))

    backend = CachePathLocks.__new__(CachePathLocks)
    backend.client = Mock(api_base="http://deadline/api/v1", timeout=30)
    backend.pid, backend.lease_ms = os.getpid(), 1000
    backend.client.session.post.return_value.json.return_value = {
        "contract": "ogmemory.pathlock.refresh_batch.v1", "status": "refreshed",
        "lease_ms": 1000, "statuses": ["pending"],
    }
    leases = [{"path": "/local/accounts/acme/a", "owner": "a" * 32}]
    assert backend.refresh_many("acme", leases, deadline=renewal_clock.now+0.2) == ["pending"]
    args = backend.client.session.post.call_args.kwargs
    assert args["timeout"].total == pytest.approx(0.2)
    assert 0 < json.loads(args["data"])["timeout_ms"] <= 200

    class Native:
        def pathlock_execute(self, request):
            self.request = request
            return {"contract": "ogmemory.pathlock.refresh_batch.v1", "status": "refreshed",
                    "lease_ms": 1000, "statuses": ["acquired"]}

    backend.client = Native()
    assert backend.refresh_many("acme", leases, deadline=renewal_clock.now+0.2) == ["acquired"]
    assert 0 < backend.client.request["timeout_ms"] <= 200


def test_expired_refresh_never_sends_request():
    import time

    backend = CachePathLocks.__new__(CachePathLocks)
    backend._request = Mock()
    with pytest.raises(TimeoutError):
        backend.refresh_many("acme", [], deadline=time.monotonic()-1)
    backend._request.assert_not_called()


def test_slow_first_chunk_cannot_block_later_chunk_in_same_account(renewal_clock):
    scheduler = _Renewals()
    blocked, resume, healthy = Event(), Event(), Event()
    entries = []

    def refresh(scope, leases, *, deadline, **kwargs):
        if len(leases) == 64:
            blocked.set()
            assert resume.wait(10)
        else:
            assert len(leases) == 1
            assert blocked.wait(5)
            assert not resume.is_set()
            healthy.set()
        return ["acquired"] * len(leases)

    backend = SimpleNamespace(client=SimpleNamespace(api_base="http://chunks"),
                              lease_ms=1000, refresh_many=refresh)
    try:
        with scheduler.condition:
            for i in range(65):
                item = scheduler.add(backend, "acme", f"/local/accounts/acme/{i}", f"{i:032x}", Event())
                item.due = 0
                entries.append(item)
        assert blocked.wait(2)
        assert healthy.wait(5)
        assert not resume.is_set()
        assert not entries[-1].lost.is_set()
    finally:
        resume.set()
        for item in entries:
            scheduler.remove(item)


def test_batch_thread_start_failure_releases_slot_and_waiters(monkeypatch, renewal_clock):
    from fs.agfs_adapter import pathlock_renewal

    thread = pathlock_renewal.Thread

    def create_thread(*args, **kwargs):
        worker = thread(*args, **kwargs)
        if kwargs.get("name") == "cache-pathlock-batch":
            worker.start = Mock(side_effect=RuntimeError("thread unavailable"))
        return worker

    monkeypatch.setattr(pathlock_renewal, "Thread", create_thread)
    scheduler = _Renewals()
    backend = SimpleNamespace(client=SimpleNamespace(api_base="http://no-thread"),
                              lease_ms=1000, refresh_many=Mock())
    with scheduler.condition:
        item = scheduler.add(backend, "acme", "/local/accounts/acme/a", "a" * 32, Event())
        item.due = 0
    assert item.lost.wait(2)
    assert item.idle.wait(2)
    scheduler.remove(item)
    backend.refresh_many.assert_not_called()
    for worker in list(scheduler.workers.values()):
        worker.join(2)
    assert not scheduler.entries and not scheduler.inflight and not scheduler.workers


@pytest.fixture
def renewal_clock(monkeypatch):
    from fs.agfs_adapter import pathlock_renewal

    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(pathlock_renewal, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return clock


@pytest.mark.parametrize("status", ["pending", "acquired"])
@pytest.mark.parametrize("elapsed", [0.3, 1 / 3, 1.1])
def test_renewal_period_and_late_results_use_dispatch_clock(renewal_clock, status, elapsed):
    scheduler = _Renewals()

    def refresh(scope, leases, *, deadline, **kwargs):
        assert deadline == pytest.approx(100 + 1 / 3)
        renewal_clock.now = 100 + elapsed
        return [status]

    backend = SimpleNamespace(client=SimpleNamespace(api_base="http://clock"),
                              lease_ms=1000, refresh_many=refresh)
    item = entry(backend, "acme", 1)
    item.expires = 101
    scheduler.entries[item.owner] = item
    scheduler.inflight[item.authority] = 1
    scheduler._refresh(item.authority, [item])
    assert item.idle.is_set() and scheduler.inflight[item.authority] == 0
    if elapsed < 1 / 3:
        assert not item.lost.is_set()
        assert item.expires == 101
        assert item.due == pytest.approx(100 + 1 / 3)
    else:
        assert item.lost.is_set()
        assert item.owner not in scheduler.entries


def test_same_account_with_distinct_mount_prefixes_never_shares_batch(renewal_clock):
    scheduler = _Renewals()
    calls, entries = [], []
    finished = Event()

    def refresh(scope, leases, *, mount_prefix, **kwargs):
        with scheduler.condition:
            calls.append((mount_prefix, leases))
            if len(calls) == 2:
                finished.set()
        assert len(leases) == 1
        assert leases[0]["path"].startswith(mount_prefix + "/accounts/acme/")
        return ["acquired"]

    backend = SimpleNamespace(client=SimpleNamespace(api_base="http://prefixes"),
                              lease_ms=1000, refresh_many=refresh)
    try:
        with scheduler.condition:
            for i, prefix in enumerate(["/local", "/local/accounts/archive"]):
                item = scheduler.add(backend, "acme", prefix + "/accounts/acme/node", f"{i:032x}", Event(), mount_prefix=prefix)
                item.due = 0
                entries.append(item)
        assert finished.wait(5)
    finally:
        for item in entries:
            scheduler.remove(item)
    assert len(calls) == 2 and not any(item.lost.is_set() for item in entries)


@pytest.mark.parametrize("character", ["界", "😀", '"', "\n"])
def test_longest_legal_single_lease_uses_utf8_on_actual_http_send(character):
    from fs.agfs_adapter.pathlock_request import MAX_REQUEST_BYTES

    prefix = "/local/" + character * ((4096 - 100) // len(character.encode("utf-8")))
    path = prefix + "/accounts/acme/node"
    assert len(path.encode("utf-8")) <= 4096
    backend = CachePathLocks.__new__(CachePathLocks)
    backend.pid, backend.lease_ms = os.getpid(), 60000
    backend.client = Mock(api_base="http://long/api/v1", timeout=3)
    item = entry(backend, "acme", 1, path)
    item.mount_prefix = prefix
    batches = list(_Renewals.batches([item]))
    if character in {"\n", '"'}:
        # Mandatory JSON escapes can make even one item too large. It is
        # rejected locally rather than sent or allowed to kill the dispatcher.
        assert not batches and item.lost.is_set()
        backend.client.session.post.assert_not_called()
        return
    assert batches == [[item]] and not item.lost.is_set()
    backend.client.session.post.return_value.json.return_value = {
        "contract": "ogmemory.pathlock.refresh_batch.v1", "status": "refreshed",
        "lease_ms": 60000, "statuses": ["acquired"],
    }
    assert backend.refresh_many("acme", [lease_request(item)], mount_prefix=prefix) == ["acquired"]
    body = backend.client.session.post.call_args.kwargs["data"]
    assert len(body) <= MAX_REQUEST_BYTES
    assert json.loads(body)["leases"][0]["path"] == path
    if character in {"界", "😀"}:
        assert character.encode("utf-8") in body


def test_oversized_single_entry_does_not_stop_healthy_renewals(renewal_clock):
    scheduler = _Renewals()
    renewed = Event()
    backend = SimpleNamespace(client=SimpleNamespace(api_base="http://oversized"), lease_ms=1000,
                              refresh_many=Mock(side_effect=lambda *args, **kwargs: renewed.set() or ["acquired"]))
    bad = entry(backend, "acme", 1, "/local/accounts/acme/" + "\x01" * 4000)
    good = entry(backend, "acme", 2)
    bad.expires = good.expires = 101
    bad.idle.set()
    good.idle.set()
    from threading import Thread

    with scheduler.condition:
        scheduler.entries = {item.owner: item for item in [bad, good]}
        scheduler.inflight[bad.authority] = 0
        worker = Thread(target=scheduler._run, args=(bad.authority,), daemon=True)
        scheduler.workers[bad.authority] = worker
        worker.start()
    try:
        assert renewed.wait(5)
        assert bad.lost.is_set() and not good.lost.is_set()
        assert backend.refresh_many.call_args.args[1] == [lease_request(good)]
    finally:
        for item in [bad, good]:
            scheduler.remove(item)
        worker.join(5)
    assert not worker.is_alive() and not scheduler.entries
