# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Scene-card projection through the shared lexical-index contract."""

from collections.abc import Iterable, Sequence
from contextlib import contextmanager, nullcontext
from threading import Condition, Lock, RLock
from time import monotonic
from typing import Protocol

from core.lexical import LexicalIndex, LexicalRecord, purge_lexical_account
from fs.sql_adapter.tenant_fence import AccountFenceBusyError, InactiveAccountError
from providers.tenant_index import lexical_rebuild_scope
from scene.models import SceneSnapshot


class SceneCandidateIndex(Protocol):
    def search(self, query: str, snapshot: SceneSnapshot, limit: int) -> Sequence[str]: ...

    def close(self, timeout: float = 5.0) -> bool: ...


class SceneProjectionQueue(Protocol):
    def pending_projections(self, limit: int = 20) -> Iterable[SceneSnapshot]:
        """Yield detached snapshots awaiting publication."""
        ...

    def publish_projection(self, snapshot: SceneSnapshot, publish) -> bool:
        """Confirm durable publication under a shared scope lock and revision fence."""
        ...


class SceneIndexRefresh:
    def __init__(self, queue: SceneProjectionQueue, index: "LazySceneIndex"):
        self.queue, self.index = queue, index

    def __call__(self):
        for snapshot in self.queue.pending_projections():
            try:
                self.index.publish(snapshot)
            except (AccountFenceBusyError, InactiveAccountError):
                continue


class LexicalSceneIndex:
    """Publish scene cards and validate search hits against canonical revisions."""

    def __init__(self, index: LexicalIndex):
        self.index = index

    def close(self, timeout: float = 5.0) -> bool:
        return self.index.close(timeout=timeout)

    def delete_account_data(self, account_id: str) -> int:
        return purge_lexical_account(self.index, account_id)

    def publish(self, snapshot: SceneSnapshot) -> None:
        records = []
        for scene in snapshot.scenes:
            if scene.status != "ACTIVE":
                continue
            cluster = scene.cluster
            identity = f"{snapshot.account_id}/{snapshot.owner_space}/{scene.scene_id}"
            records.append(LexicalRecord(
                identity, identity, 0,
                "\n".join((cluster.label, cluster.summary,
                           " ".join(value for _, value in cluster.boundary))),
                snapshot.account_id, snapshot.owner_space,
                {"scene_id": scene.scene_id, "scene_version": scene.version,
                 "context_type": "SCENE"},
            ))
        with lexical_rebuild_scope(self.index, snapshot.account_id, snapshot.owner_space) as rebuild:
            if not self.index.replace_scopes(
                rebuild_id=rebuild, account_id=snapshot.account_id,
                owner_spaces=[snapshot.owner_space], records=records,
            ):
                raise RuntimeError("scene lexical projection changed during publication")

    def search(self, query: str, snapshot: SceneSnapshot, limit: int) -> list[str]:
        versions = {s.scene_id: s.version for s in snapshot.scenes if s.status == "ACTIVE"}
        hits = self.index.search(query, limit, {
            "account_id": snapshot.account_id, "owner_space": [snapshot.owner_space],
            "context_type": "SCENE",
        })
        return list(dict.fromkeys(
            h.metadata["scene_id"] for h in hits
            if h.score > 0 and h.metadata.get("scene_id") in versions
            and h.metadata.get("scene_version") == versions[h.metadata["scene_id"]]
        ))


class LazySceneIndex:
    """Initialize the shared lexical provider on the first enabled search."""

    def __init__(self, factory, *, projection_queue: SceneProjectionQueue | None = None):
        self._factory = factory
        self.projection_queue = projection_queue
        self._index = None
        self._revisions = {}
        self._account_epochs = {}
        self._scope_locks = {}
        self._init_lock = Lock()
        self._lock = RLock()
        self._idle = Condition(self._lock)
        self._active_ops = 0
        self._closing = False
        self._closed = False

    @property
    def initialized(self):
        with self._lock:
            return self._index is not None and not self._closed and not self._closing

    def _initialize_index(self):
        with self._init_lock:
            with self._lock:
                if self._closed or self._closing:
                    raise RuntimeError("scene lexical index is closed")
                if self._index is not None:
                    return self._index
            created = LexicalSceneIndex(self._factory())
            with self._lock:
                if not (self._closed or self._closing):
                    self._index = created
                    return self._index
            created.close()
            raise RuntimeError("scene lexical index is closed")

    @contextmanager
    def _operation(self):
        with self._lock:
            if self._closed or self._closing:
                raise RuntimeError("scene lexical index is closed")
            self._active_ops += 1
            index = self._index
        try:
            if index is None:
                index = self._initialize_index()
            yield index
        finally:
            with self._lock:
                self._active_ops -= 1
                if self._active_ops == 0:
                    self._idle.notify_all()

    def _record_revision(self, scope: tuple[str, str], revision: int, epoch: int) -> None:
        with self._lock:
            if self._account_epochs.get(scope[0], 0) == epoch:
                self._revisions[scope] = max(self._revisions.get(scope, -1), revision)

    def publish(self, snapshot):
        scope = snapshot.account_id, snapshot.owner_space
        with self._operation() as index:
            if self.projection_queue is None:
                with self._lock:
                    guard = self._scope_locks.setdefault(scope, Lock())
            else:
                guard = nullcontext()
            with guard:
                with self._lock:
                    if snapshot.revision <= self._revisions.get(scope, -1):
                        return
                    epoch = self._account_epochs.get(snapshot.account_id, 0)
                if self.projection_queue is None:
                    index.publish(snapshot)
                elif not self.projection_queue.publish_projection(snapshot, index.publish):
                    return
                self._record_revision(scope, snapshot.revision, epoch)

    def search(self, query, snapshot, limit):
        self.publish(snapshot)
        with self._operation() as index:
            return index.search(query, snapshot, limit)

    def invalidate_account(self, account_id: str) -> None:
        with self._lock:
            self._account_epochs[account_id] = self._account_epochs.get(account_id, 0) + 1
            for scope in [key for key in self._revisions if key[0] == account_id]:
                self._revisions.pop(scope, None)
            for scope in [key for key in self._scope_locks if key[0] == account_id]:
                self._scope_locks.pop(scope, None)

    def delete_account_data(self, account_id: str) -> int:
        self.invalidate_account(account_id)
        with self._operation() as index:
            deleted = index.delete_account_data(account_id)
        self.invalidate_account(account_id)
        return deleted

    def close(self, timeout=5.0):
        deadline = monotonic() + max(0, timeout)
        with self._lock:
            if self._closed:
                return True
            self._closing = True
            while self._active_ops > 0:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return False
                self._idle.wait(remaining)
            if self._index is not None and not self._index.close(timeout=max(0, deadline - monotonic())):
                return False
            self._closed = True
            return True
