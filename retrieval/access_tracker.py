# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Access tracking for memory nodes."""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from logging import getLogger
from threading import Lock

from retrieval.identity import canonical_uri

logger = getLogger(__name__)
_BUCKET_SECONDS = 24 * 3600


@dataclass(slots=True)
class _Bucket:
    count: int = 0
    pending: int = 0
    last: float = 0


class AccessTracker:
    """Keep recent authorized retrieval hits in bounded UTC-day buckets."""

    def __init__(self, window_days: int = 30, *, max_uris: int = 20_000, fs_factory=None, default_context=None, record_scope=None):
        self._hits: OrderedDict[str, dict[int, _Bucket]] = OrderedDict()
        self._window_seconds = window_days * _BUCKET_SECONDS
        self._bucket_count = window_days + 1
        self._max_uris = max_uris
        self._lock = Lock()
        self._flush_lock = Lock()
        self._fs_factory = fs_factory
        self._fs = None
        self._default_context = default_context
        self._record_scope = record_scope

    def _shared_fs(self):
        with self._lock:
            if self._fs is None:
                self._fs = self._fs_factory()
            return self._fs

    def guard(self, uri, ctx):
        if self._fs_factory is None:
            return nullcontext()
        return self._shared_fs().memory_identity_lock(canonical_uri(uri), ctx)

    @staticmethod
    def _expire(buckets, cutoff):
        for index, bucket in tuple(buckets.items()):
            if bucket.last <= cutoff:
                del buckets[index]

    def record_hits(self, uris: Iterable[str], ctx=None) -> None:
        """Count each canonical node once per authorized retrieval."""
        if self._fs_factory is not None:
            with self._record_scope() if self._record_scope else nullcontext(True) as admitted:
                if admitted:
                    self._record_shared_hits(uris, ctx)
            return
        with self._lock:
            now = time.time()
            day = int(now // _BUCKET_SECONDS)
            index = day % self._bucket_count
            for uri in dict.fromkeys(canonical_uri(uri) for uri in uris):
                buckets = self._hits.setdefault(uri, {})
                self._hits.move_to_end(uri)
                bucket = buckets.get(index)
                if bucket is None or int(bucket.last // _BUCKET_SECONDS) != day:
                    bucket = buckets[index] = _Bucket()
                bucket.count += 1
                bucket.pending += 1
                bucket.last = max(bucket.last, now)
                if len(self._hits) > self._max_uris:
                    self._hits.popitem(last=False)

    def _record_shared_hits(self, uris, ctx):
        from core.dreaming_access import record_access
        from core.errors import ConcurrentModificationError, NodeNotFoundError

        fs, ctx = self._shared_fs(), ctx or self._default_context
        for uri in sorted(set(canonical_uri(uri) for uri in uris)):
            with self.guard(uri, ctx):
                for attempt in range(3):
                    try:
                        node = fs.read_node(uri, ctx)
                        fs.record_dreaming_access(node, ctx, record_access(node.metadata, time.time(), self._window_seconds))
                        break
                    except NodeNotFoundError:
                        break
                    except ConcurrentModificationError:
                        if attempt == 2:
                            raise
                        time.sleep(.01 * (attempt + 1))

    def flush_to_metadata(self, fs, ctx) -> int:
        """Publish pending hits for callers that opt into metadata writes."""
        updated = 0
        with self._flush_lock:
            with self._lock:
                uris = tuple(self._hits)
            for uri in uris:
                with self._lock:
                    buckets = self._hits.get(uri, {})
                    self._expire(buckets, time.time() - self._window_seconds)
                    pending = [(bucket, bucket.pending, bucket.last) for bucket in buckets.values()
                               if bucket.pending]
                if not pending:
                    continue
                try:
                    node = fs.read_node(uri, ctx)
                    last = _timestamp(max(last for _, _, last in pending))
                    node.metadata["last_accessed_at"] = max(last, node.metadata.get("last_accessed_at") or "")
                    node.metadata["hit_count_30d"] = node.metadata.get("hit_count_30d", 0) + sum(
                        count for _, count, _ in pending
                    )
                    fs.write_node(node, ctx)
                except Exception as exc:
                    logger.warning("Failed to flush stats for %s: %s", uri, exc)
                    continue
                with self._lock:
                    for bucket, count, _ in pending:
                        bucket.pending -= count
                updated += 1
        return updated

    def get_stats(self, uri: str, ctx=None) -> dict:
        """Return the rolling count and the UTC time of the most recent hit."""
        uri = canonical_uri(uri)
        if self._fs_factory is not None:
            from core.dreaming_access import access_stats

            node = self._shared_fs().read_node(uri, ctx or self._default_context)
            return {"uri": uri, **access_stats(node.metadata, time.time(), self._window_seconds)}
        with self._lock:
            buckets = self._hits.get(uri, {})
            self._expire(buckets, time.time() - self._window_seconds)
            hits = sum(bucket.count for bucket in buckets.values())
            pending = sum(bucket.pending for bucket in buckets.values())
            last = max((bucket.last for bucket in buckets.values()), default=None)
        return {
            "uri": uri,
            "buffered_hits": pending,
            "hit_count_30d": hits,
            "last_accessed_at": _timestamp(last) if last is not None else None,
        }


def _timestamp(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))
