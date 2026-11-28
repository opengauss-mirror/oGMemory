"""One renewal worker per authority; account scopes and owner results stay separate."""

import json
import os
import time
from dataclasses import dataclass, field
from threading import Condition, Event, Thread


@dataclass
class _Renewal:
    backend: object
    scope: str
    path: str
    owner: str
    lost: Event
    due: float
    idle: Event = field(default_factory=Event)

    @property
    def authority(self):
        return self.backend.client.api_base

    @property
    def group(self):
        return self.backend.lease_ms, self.scope


class _Renewals:
    def __init__(self):
        self.condition = Condition()
        self.entries = {}
        self.workers = {}

    def add(self, backend, scope, path, owner, lost):
        entry = _Renewal(backend, scope, path, owner, lost,
                         time.monotonic() + backend.lease_ms / 3000)
        entry.idle.set()
        with self.condition:
            self.entries[owner] = entry
            if entry.authority not in self.workers:
                worker = Thread(target=self._run, args=(entry.authority,), daemon=True,
                                name="cache-pathlock-renew")
                self.workers[entry.authority] = worker
                try:
                    worker.start()
                except Exception:
                    del self.workers[entry.authority]
                    del self.entries[owner]
                    raise
            self.condition.notify_all()
        return entry

    def remove(self, entry):
        with self.condition:
            self.entries.pop(entry.owner, None)
            self.condition.notify_all()
        # Release/close must wait for any renewal already using this client.
        entry.idle.wait()

    @staticmethod
    def batches(entries):
        batch = []
        paths = set()
        base_size = len(json.dumps({"op": "refresh_batch", "scope": entries[0].scope, "leases": []}))
        size = base_size
        for entry in entries:
            item_size = len(json.dumps({"path": entry.path, "owner": entry.owner})) + 2
            # An expired local owner may still overlap its successor's registration.
            # Keep duplicate paths out of one server request so healthy owners renew.
            if batch and (len(batch) == 64 or size + item_size > 15000 or entry.path in paths):
                yield batch
                batch, paths, size = [], set(), base_size
            batch.append(entry)
            paths.add(entry.path)
            size += item_size
        if batch:
            yield batch

    def _run(self, authority):
        while True:
            with self.condition:
                entries = [entry for entry in self.entries.values() if entry.authority == authority]
                if not entries:
                    del self.workers[authority]
                    return
                now = time.monotonic()
                delay = min(entry.due for entry in entries) - now
                if delay > 0:
                    self.condition.wait(delay)
                    continue
                due_groups = {entry.group for entry in entries if entry.due <= now}
                groups = {}
                for entry in entries:
                    if entry.group in due_groups:
                        groups.setdefault(entry.group, []).append(entry)
                        entry.due = now + entry.backend.lease_ms / 3000
                        entry.idle.clear()
            for entries in groups.values():
                for batch in self.batches(entries):
                    try:
                        statuses = batch[0].backend.refresh_many(
                            batch[0].scope, [{"path": entry.path, "owner": entry.owner} for entry in batch],
                        )
                        if len(statuses) != len(batch):
                            raise RuntimeError("invalid renewal batch length")
                    except Exception:
                        statuses = ["error"] * len(batch)
                    with self.condition:
                        for entry, status in zip(batch, statuses, strict=True):
                            if status not in {"pending", "acquired"}:
                                entry.lost.set()
                                self.entries.pop(entry.owner, None)
                            entry.idle.set()


renewals = _Renewals()


def _after_fork():
    global renewals
    renewals = _Renewals()


os.register_at_fork(after_in_child=_after_fork)
