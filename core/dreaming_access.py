"""Incarnation-bound, bounded access windows shared through canonical metadata."""

import time

from core.dreaming_evidence import node_created_at

ACCESS_KEY = "dreaming_access_v1"


def _days(metadata, now, window_seconds):
    state = metadata.get(ACCESS_KEY) or {}
    if state.get("created_at") != node_created_at(metadata):
        return {}
    return {day: dict(bucket) for day, bucket in state.get("days", {}).items()
            if bucket["last"] > now - window_seconds}


def record_access(metadata, now, window_seconds):
    days = _days(metadata, now, window_seconds)
    bucket = days.setdefault(str(int(now // 86400)), {"count": 0, "last": now})
    bucket["count"] += 1
    bucket["last"] = max(bucket["last"], now)
    return {"created_at": node_created_at(metadata), "days": days}


def access_stats(metadata, now, window_seconds):
    days = _days(metadata, now, window_seconds)
    last = max((bucket["last"] for bucket in days.values()), default=None)
    return {"buffered_hits": 0, "hit_count_30d": sum(bucket["count"] for bucket in days.values()),
            "last_accessed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(last)) if last is not None else None}
