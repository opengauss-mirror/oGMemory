from contextlib import nullcontext

import pytest

from retrieval.access_tracker import AccessTracker


@pytest.mark.parametrize("invalidate_at", ["read", "write"])
def test_shared_access_records_available_hits_during_node_removal(invalidate_at):
    from core.dreaming_access import ACCESS_KEY
    from core.errors import NodeNotFoundError
    from core.models import ContextNode, RequestContext
    from tests.unit.commit.test_memory_identity import MemoryFS

    removed = "ctx://account/users/alice/memories/preferences/a_removed"
    live = "ctx://account/users/alice/memories/preferences/z_live"
    ctx = RequestContext("account", "alice", "agent", "session", "trace")

    class AccessFS(MemoryFS):
        def memory_identity_lock(self, uri, ctx):
            return nullcontext()

        def record_dreaming_access(self, node, ctx, access):
            if node.uri == removed:
                self.archive_node(node.uri, ctx)
                raise NodeNotFoundError(node.uri)
            self.nodes[node.uri].metadata[ACCESS_KEY] = access

    fs = AccessFS()
    for uri in (removed, live):
        fs.write_node(ContextNode(uri, "MEMORY", "preference", 4, ctx.user_space_name(),
            "English report", "English report", "English report",
            {"created_at": "2026-11-28T00:00:00Z"}), ctx)
    if invalidate_at == "read":
        fs.archive_node(removed, ctx)
    tracker = AccessTracker(fs_factory=lambda: fs)

    tracker.record_hits([removed, live], ctx)

    assert tracker.get_stats(live, ctx)["hit_count_30d"] == 1


def test_shared_access_window_retains_recent_observations():
    from core.dreaming_access import ACCESS_KEY, access_stats, record_access

    window = 30 * 86400
    metadata = {"created_at": "1970-01-01T00:00:00Z"}
    for now in (0, 86400):
        metadata[ACCESS_KEY] = record_access(metadata, now, window)
    assert access_stats(metadata, 86400, window)["hit_count_30d"] == 2
    metadata[ACCESS_KEY] = record_access(metadata, 32 * 86400, window)
    assert access_stats(metadata, 32 * 86400, window)["hit_count_30d"] == 1
    assert len(metadata[ACCESS_KEY]["days"]) == 1


def test_access_heat_counts_each_canonical_node_once_per_retrieval():
    tracker = AccessTracker()
    uri = "ctx://account/users/user/memories/preferences/report"
    aliases = [uri, uri + "/content.md", uri + "/.abstract.md", uri + "/.overview.md", uri + "/"]
    tracker.record_hits(iter(aliases))
    tracker.record_hits([uri + "/content.md", uri + "/content.md"])

    for alias in aliases:
        stats = tracker.get_stats(alias)
        assert stats["uri"] == uri
        assert stats["hit_count_30d"] == stats["buffered_hits"] == 2


def test_access_heat_tracks_distinct_hits_in_rolling_window(monkeypatch):
    day_seconds = 24 * 3600
    now = 30.0
    monkeypatch.setattr("retrieval.access_tracker.time.time", lambda: now)
    tracker = AccessTracker()
    uri = "ctx://account/users/user/memories/entities/receiver"
    tracker.record_hits([uri, uri])

    now += day_seconds
    tracker.record_hits([uri])
    assert tracker.get_stats(uri) == {
        "uri": uri,
        "buffered_hits": 2,
        "hit_count_30d": 2,
        "last_accessed_at": "1970-01-02T00:00:30Z",
    }

    now += 29 * day_seconds + 1
    assert tracker.get_stats(uri) == {
        "uri": uri,
        "buffered_hits": 1,
        "hit_count_30d": 1,
        "last_accessed_at": "1970-01-02T00:00:30Z",
    }
