from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from commit.dreaming import Dreaming, _semantic_pair, maintenance_event, recall_eligible, review
from core.models import ContextNode, RequestContext
from core.dreaming_evidence import node_created_at
from retrieval.context_reader import project_memory_unit


CTX = RequestContext("ac", "alice", "helper", "session", "trace")


def memory(key, created_at, *, version=1):
    text = "项目 A 的周报用英文"
    return ContextNode(
        uri=f"ctx://ac/users/alice/memories/preferences/{key}",
        context_type="MEMORY",
        category="preference",
        level=4,
        owner_space="user:alice",
        abstract=text,
        overview=text,
        content=text,
        metadata={
            "routing_key": "weekly_report_language",
            "scope_ref": "project_a",
            "created_at": created_at,
            "version": version,
        },
    )


def test_committed_duplicates_select_stable_representative():
    original = memory("weekly_report_language", "2026-10-01T00:00:00Z")
    duplicate = memory("weekly_report_language_2", "2026-10-02T00:00:00Z")
    fs = Mock()
    fs.read_node.return_value = duplicate
    fs.dreaming_duplicates.return_value = [original]
    fs.merge_dreaming_duplicate.return_value = True
    event = maintenance_event(duplicate.uri, duplicate.metadata["version"])

    Dreaming(fs).process(event, CTX)

    fs.read_node.assert_called_once_with(duplicate.uri, CTX)
    fs.merge_dreaming_duplicate.assert_called_once_with(original, duplicate, CTX)


def test_committed_observation_gets_lifecycle_review():
    node = memory("weekly_report_language", "2026-10-01T00:00:00Z", version=3)
    fs = Mock()
    fs.read_node.return_value = node
    fs.dreaming_duplicates.return_value = []

    Dreaming(fs).process(maintenance_event(node.uri, node.metadata["version"]), CTX)

    saved_node, saved_ctx, result = fs.record_dreaming_review.call_args.args
    assert saved_node == node
    assert saved_ctx == CTX
    assert result["version"] == node.metadata["version"]
    assert result["lifecycle"]["tier"] == "warm"


@pytest.mark.parametrize("who", [None, "user", "<user>", "用户", "alice"])
def test_semantic_preferences_compare_the_same_owner(who):
    original = memory("unsweetened_drinks", "2026-10-01T00:00:00Z")
    later = memory("sugar_free_beverages", "2026-10-02T00:00:00Z")
    for node, key, holder, fact in ((original, "unsweetened_drinks", "alice", "Tea without sugar."),
                                    (later, "sugar_free_beverages", who, "Coffee without sugar.")):
        node.metadata.update(routing_key=key, who=holder, provenance_ids=["source-" + key])
        node.abstract = node.content = fact
        node.overview = "- " + fact
        node.content = "# Drinks\n- " + fact
    llm = Mock()
    llm.complete_json.return_value = {"relationship": "compatible"}

    canonical, source, layers = _semantic_pair(original, later, llm)

    assert canonical.uri == original.uri and source.uri == later.uri
    assert "Tea without sugar." in layers["content"] and "Coffee without sugar." in layers["content"]


def test_search_heat_is_published_during_semantic_assessment():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, RLock

    from core.dreaming_access import ACCESS_KEY
    from retrieval.access_tracker import AccessTracker
    from tests.unit.commit.test_memory_identity import MemoryFS

    node = memory("weekly_report_language", "2026-10-01T00:00:00Z")
    peer = memory("weekly_report_other", "2026-10-02T00:00:00Z")
    peer.content = "Write the weekly report in French."
    node.metadata["provenance_ids"] = peer.metadata["provenance_ids"] = ["source"]
    entered, release, lock = Event(), Event(), RLock()

    class AccessFS(MemoryFS):
        def memory_identity_lock(self, uri, ctx):
            return lock

        def dreaming_candidates(self, node, ctx):
            return [peer]

        def record_dreaming_access(self, node, ctx, access):
            self.nodes[node.uri].metadata[ACCESS_KEY] = access

        def record_dreaming_review(self, node, ctx, assessment):
            self.nodes[node.uri].metadata["dreaming_review"] = assessment

    fs, llm = AccessFS(), Mock()
    fs.merge_dreaming_duplicate = Mock()
    fs.write_node(node, CTX)
    tracker = AccessTracker(fs_factory=lambda: fs)

    def classify(*args):
        entered.set()
        assert release.wait(10)
        return {"relationship": "independent"}

    llm.complete_json.side_effect = classify
    worker = Dreaming(fs, enqueue_after_projection=True, llm=llm, outbox=Mock(),
                     access_stats=tracker.get_stats, access_guard=tracker.guard)
    with ThreadPoolExecutor(max_workers=2) as pool:
        background = pool.submit(worker.process, maintenance_event(node.uri, 1), CTX)
        try:
            assert entered.wait(5)
            for _ in range(10):
                pool.submit(tracker.record_hits, [node.uri], CTX).result(timeout=5)
            assert tracker.get_stats(node.uri, CTX)["hit_count_30d"] == 10
        finally:
            release.set()
        background.result(timeout=5)
    assert fs.read_node(node.uri, CTX).metadata["dreaming_review"]["lifecycle"]["tier"] == "hot"


def test_projection_queues_current_node_revision_before_acknowledgement():
    node = memory("weekly_report_language", "2026-10-01T00:00:00Z", version=5)
    fs, outbox = Mock(), Mock()
    fs.read_node.return_value = node
    outbox.get_event_status.return_value = None

    Dreaming(fs, enqueue_after_projection=True).projection_ready(node.uri, CTX, outbox)

    event, target = outbox.persist_event.call_args.args
    assert target == node.uri
    assert event.event_id == maintenance_event(node.uri, 5, created_at=node_created_at(node.metadata)).event_id
    assert event.payload["version"] == 5


def test_agent_maintenance_uses_agent_owner_context():
    from index.outbox_worker import OutboxWorker

    event = maintenance_event("ctx://ac/agents/helper/memories/experiences/batches", 1)
    ctx = OutboxWorker._build_request_context(None, event)

    assert (ctx.account_id, ctx.user_id, ctx.agent_id) == ("ac", "", "helper")


@pytest.mark.parametrize("enqueue_after_projection,version,promoted", [
    pytest.param(True, 5, False, id="first-agfs-sweep"),
    pytest.param(False, 5, False, id="sql-sweep"),
    pytest.param(True, 4, True, id="daily-promotion-support-recheck"),
])
def test_sweep_queues_existing_memory(monkeypatch, enqueue_after_projection, version, promoted):
    now = datetime(2026, 11, 28, 12, tzinfo=UTC)
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    monkeypatch.setattr("commit.dreaming.datetime", clock)
    key = "derived_weekly_report" if promoted else "weekly_report_language"
    node = memory(key, "2024-10-01T00:00:00Z", version=version)
    if promoted:
        node.metadata["dreaming_promotion"] = {"parents": [{"uri": "ctx://ac/users/alice/memories/events/review"}]}
    fs, outbox = Mock(), Mock()
    fs.iter_dreaming_nodes.return_value = [(node, CTX)]

    Dreaming(fs, enqueue_after_projection=enqueue_after_projection, outbox=outbox).sweep(["ac"])

    event, event_ctx = outbox.register_once.call_args.args
    assert event_ctx == CTX
    assert event.event_id == maintenance_event(node.uri, version, day=now.date() if promoted else None,
                                               created_at=node_created_at(node.metadata)).event_id


def test_dreaming_projects_each_valid_card_fact_with_its_context_and_sources():
    node = memory("weekly_report_language", "2026-10-01T00:00:00Z")
    node.content = "# Weekly report\n- Use English\n  Except quoted statements\n- Submit on Monday"
    node.overview = "- Language\n- Submission"
    node.metadata["provenance_ids"] = ["source-1"]
    node.metadata["dreaming_review"] = review(node, datetime(2026, 11, 21, tzinfo=UTC))

    facts = node.metadata["dreaming_review"]["facts"]
    assert len(facts) == 2
    key = next(key for key, fact in facts.items() if fact["abstract"] == "Use English")
    projected = project_memory_unit(node, key)
    assert projected.content == "# Weekly report\n- Use English\n  Except quoted statements"
    assert projected.metadata["provenance_ids"] == ["source-1"]


def test_historical_projection_uses_the_same_source_backed_validity_window():
    node = memory("weekly_report_language", "2026-10-01T00:00:00Z")
    node.metadata["valid_from"] = "2026-10-01T00:00:00Z"
    node.metadata["valid_to"] = "2026-11-01T00:00:00Z"
    node.metadata["dreaming_review"] = review(node, datetime(2026, 11, 21, tzinfo=UTC))

    assert recall_eligible(node.metadata, datetime(2026, 10, 20, tzinfo=UTC))
    assert node.metadata["dreaming_review"]["valid_to"] == "2026-11-01T00:00:00+00:00"


def test_background_merges_equivalent_wording_into_stable_uri():
    before = memory("report_language", "2026-10-01T00:00:00Z")
    after = memory("report_language_copy", "2026-11-01T00:00:00Z")
    after.content = "请用英文撰写项目 A 的周报"
    before.metadata["provenance_ids"] = ["session-a"]
    after.metadata["provenance_ids"] = ["session-b"]
    llm = Mock()
    llm.complete_json.return_value = {"relationship": "equivalent"}

    assert _semantic_pair(after, before, llm) == (before, after, None)


def test_complementary_cards_publish_both_source_facts():
    prior = memory("report_language", "2026-10-01T00:00:00Z")
    latest = memory("report_details", "2026-11-01T00:00:00Z")
    prior.content = "# 周报\n- 使用英文\n  保留引用原文"
    prior.overview = "- 用英文"
    latest.content = "# 周报\n- 周一提交"
    latest.overview = "- 周一截止"
    prior.metadata["provenance_ids"] = ["session-a"]
    latest.metadata["provenance_ids"] = ["session-b"]
    llm = Mock()
    llm.complete_json.return_value = {"relationship": "compatible"}

    canonical, source, layers = _semantic_pair(latest, prior, llm)

    assert canonical == prior
    assert source == latest
    assert layers["content"] == "# 周报\n- 使用英文\n  保留引用原文\n- 周一提交"
    assert layers["overview"] == "- 用英文\n- 周一截止"
