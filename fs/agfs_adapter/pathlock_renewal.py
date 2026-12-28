"""Bounded renewal batches; slow requests cannot serialize unrelated leases."""

import os
import time
from dataclasses import dataclass, field
from threading import Condition, Event, Thread

from .pathlock_request import MAX_REQUEST_BYTES, encode_request, lease_request, refresh_request

MAX_INFLIGHT_BATCHES = 4


@dataclass
class _Renewal:
    backend: object
    scope: str
    path: str
    owner: str
    lost: Event
    due: float
    expires: float = float("inf")
    mount_prefix: str | None = None
    idle: Event = field(default_factory=Event)

    @property
    def authority(self):
        return self.backend.client.api_base

    @property
    def group(self):
        return self.backend.lease_ms, self.scope, self.mount_prefix


class _Renewals:
    def __init__(self):
        self.condition = Condition()
        self.entries = {}
        self.workers = {}
        self.inflight = {}

    def add(self, backend, scope, path, owner, lost, *, expires_at=None, mount_prefix=None):
        now, ttl = time.monotonic(), backend.lease_ms / 1000
        expires = now + ttl if expires_at is None else expires_at
        entry = _Renewal(backend, scope, path, owner, lost,
                         min(now + ttl / 3, expires - 2 * ttl / 3), expires, mount_prefix)
        entry.idle.set()
        with self.condition:
            self.entries[owner] = entry
            if entry.authority not in self.workers:
                worker = Thread(target=self._run, args=(entry.authority,), daemon=True,
                                name="cache-pathlock-renew")
                self.workers[entry.authority] = worker
                self.inflight[entry.authority] = 0
                try:
                    worker.start()
                except Exception:
                    del self.workers[entry.authority]
                    del self.inflight[entry.authority]
                    del self.entries[owner]
                    raise
            self.condition.notify_all()
        return entry

    def remove(self, entry):
        with self.condition:
            self.entries.pop(entry.owner, None)
            self.condition.notify_all()
        # Keep clients alive until a native/HTTP call already using them returns.
        entry.idle.wait()

    @staticmethod
    def batches(entries):
        batch, leases, paths = [], [], set()
        for entry in entries:
            item = lease_request(entry)
            # A single lease cannot be split. Isolate an oversized entry instead
            # of sending it or terminating the authority's renewal dispatcher.
            single = refresh_request(entry.scope, [item], 300000, entry.mount_prefix)
            if len(encode_request(single)) > MAX_REQUEST_BYTES:
                entry.lost.set()
                continue
            # Budget the actual encoder, including the largest timeout field.
            if batch and (len(batch) == 64 or entry.path in paths or
                          len(encode_request(refresh_request(entry.scope, [*leases, item], 300000, entry.mount_prefix))) > MAX_REQUEST_BYTES):
                yield batch
                batch, leases, paths = [], [], set()
            batch.append(entry)
            leases.append(item)
            paths.add(entry.path)
        if batch:
            yield batch

    def _run(self, authority):
        while True:
            with self.condition:
                now = time.monotonic()
                entries = [entry for entry in self.entries.values() if entry.authority == authority]
                for entry in entries:
                    if entry.expires <= now or entry.lost.is_set():
                        entry.lost.set()
                        self.entries.pop(entry.owner, None)
                entries = [entry for entry in entries if not entry.lost.is_set()]
                if not entries:
                    if self.inflight[authority]:
                        self.condition.wait()
                        continue
                    del self.workers[authority]
                    del self.inflight[authority]
                    return
                available = [entry for entry in entries if entry.idle.is_set()]
                eligible = [entry for entry in available if entry.due <= now]
                if not eligible or self.inflight[authority] >= MAX_INFLIGHT_BATCHES:
                    wake = min(entry.expires for entry in entries)
                    if self.inflight[authority] < MAX_INFLIGHT_BATCHES and available:
                        wake = min(wake, min(entry.due for entry in available))
                    self.condition.wait(max(0, wake - now))
                    continue
                first = min(eligible, key=lambda entry: (entry.expires, entry.due))
                group = sorted((entry for entry in available if entry.group == first.group),
                               key=lambda entry: (entry.expires, entry.due))
                batch = next(self.batches(group), None)
                if batch is None:
                    continue
                for entry in batch:
                    entry.idle.clear()
                self.inflight[authority] += 1
                worker = Thread(target=self._refresh, args=(authority, batch), daemon=True,
                                name="cache-pathlock-batch")
                try:
                    worker.start()
                except Exception:
                    self._finish(authority, batch, ["error"] * len(batch), now, now)

    def _refresh(self, authority, batch):
        started = time.monotonic()
        # Keep headroom for other due work and fail closed before local expiry.
        deadline = min(min(entry.expires for entry in batch),
                       started + batch[0].backend.lease_ms / 3000)
        try:
            if deadline <= started:
                raise TimeoutError("cache pathlock renewal deadline expired")
            statuses = batch[0].backend.refresh_many(
                batch[0].scope, [lease_request(entry) for entry in batch],
                deadline=deadline, mount_prefix=batch[0].mount_prefix,
            )
            if len(statuses) != len(batch):
                raise RuntimeError("invalid renewal batch length")
        except Exception:
            statuses = ["error"] * len(batch)
        with self.condition:
            self._finish(authority, batch, statuses, started, deadline)

    def _finish(self, authority, batch, statuses, started, deadline):
        now = time.monotonic()
        for entry, status in zip(batch, statuses, strict=True):
            if (not isinstance(status, str) or status not in {"pending", "acquired"}
                    or now >= deadline or entry.lost.is_set()):
                entry.lost.set()
                self.entries.pop(entry.owner, None)
            else:
                ttl = entry.backend.lease_ms / 1000
                # Authority TIME occurs after request dispatch: this is a lower
                # bound, independent of response latency or the client's clock.
                entry.expires = started + ttl
                entry.due = started + ttl / 3
            entry.idle.set()
        self.inflight[authority] -= 1
        self.condition.notify_all()


renewals = _Renewals()


def _after_fork():
    global renewals
    renewals = _Renewals()


os.register_at_fork(after_in_child=_after_fork)
