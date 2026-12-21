"""Positive shared-space lifecycle scenarios against a dedicated SQL database."""
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from pyagfs import AGFSClient

from commit.sql_outbox_store import SQLOutboxStore
from core.models import ContextNode, IndexRecord, OutboxEvent, RequestContext
from fs.agfs_adapter.space_bridge import AGFSSpaceBridge
from fs.sql_adapter.pool import SharedConnectionPool
from index.outbox_worker import OutboxWorker
from providers.embedder.mock_embedder import MockEmbedder
from providers.vector_index.in_memory_index import InMemoryVectorIndex
from server.space_repository import SpaceRepository
from server.space_rules import digest
from service.shared_memory import SharedMemoryRetrievalService
from service.space_lifecycle import SpaceMemoryWorker


class EvidenceLLM:
    def __init__(self):
        self.calls = 0

    def complete_json(self, prompt, schema):
        self.calls += 1
        data = json.loads(prompt.split("\n", 1)[1])
        operation = {"action": "ADD", "topic": "connection-pool", "quality_score": 0.95,
                     "abstract": "Database connection pool troubleshooting",
                     "source_uris": [source["uri"] for source in data["sources"]],
                     "content": "\n\n".join(source["content"] for source in data["sources"])}
        if data["existing"]:
            operation.update(action="UPDATE", item_id=data["existing"][0]["item_id"])
        return {"operations": [operation]}


@pytest.fixture(scope="module")
def space_pool():
    dsn = os.environ.get("OGMEM_SPACE_TEST_DSN")
    if not dsn:
        pytest.skip("OGMEM_SPACE_TEST_DSN selects the dedicated SQL test database")
    pool = SharedConnectionPool(dsn, pool_size=8, dialect="auto")
    SQLOutboxStore(pool=pool)
    SpaceRepository(pool)
    yield pool
    pool.close_all()


@pytest.fixture
def shared_space(space_pool, request):
    pool = space_pool
    repo = SpaceRepository(pool, initialize=False)
    account = "lifecycle-" + uuid4().hex[:12]
    ctx = RequestContext(account, "alice", "", "", "lifecycle-test")
    with repo.transaction(account) as cur:
        cur.execute("INSERT INTO cp_accounts(account_id) VALUES(%s)", (account,))
        cur.execute("INSERT INTO cp_users(account_id,user_id,role,key) VALUES(%s,'alice','user',%s),(%s,'bob','user',%s)",
                    (account, uuid4().hex, account, uuid4().hex))
        cur.execute("INSERT INTO cp_agents(account_id,agent_id,owner_user_id) VALUES(%s,'ops-agent','alice')", (account,))
    repo.create_space(ctx, {"space_id": "ops", "name": "Operations"}, request_id=uuid4().hex)
    repo.set_members(ctx, "ops", {"members": [
        {"principal": "user:alice", "role": "manager"}, {"principal": "user:bob", "role": "member"},
        {"principal": "agent:ops-agent", "role": "member"}]}, expected_rev=1, request_id=uuid4().hex)
    repo.put_source(ctx, "ops", "ops-source", {"principal": "agent:ops-agent", "memory_types": ["case"]},
                    expected_rev=0, request_id=uuid4().hex)
    spec = {"memory_types": ["case"],
            "description": "Repeatable connection pool troubleshooting steps.",
            "output_kind": "experience", "privacy_policy": {"redact_terms": getattr(request, "param", [])},
            "trigger_policy": {"debounce_seconds": 0, "min_interval_seconds": 0, "reconcile_seconds": 1}}
    saved = repo.save_rule(ctx, "ops", "pool", {"name": "Pool troubleshooting", "spec": spec}, expected_rev=0,
                           request_id=uuid4().hex)
    source_uri = f"ctx://{account}/agents/ops-agent/memories/case/pool"
    with repo.transaction(account) as cur:
        cur.execute("""INSERT INTO context_nodes(uri,account_id,owner_space,category,context_type,content)
            VALUES(%s,%s,'agent:ops-agent','case','MEMORY','Check connection leaks and long running transactions')""", (source_uri, account))
    llm = EvidenceLLM()
    worker = SpaceMemoryWorker(repo, llm, worker_count=1)
    yield repo, ctx, source_uri, worker, llm, saved


@pytest.fixture(params=["sql", "agfs"])
def published_space(shared_space, request):
    repo = shared_space[0]
    if request.param == "agfs":
        path = os.environ.get("OGMEM_SPACE_TEST_CONFIG")
        if not path:
            pytest.skip("OGMEM_SPACE_TEST_CONFIG selects the AGFS content deployment")
        environment = json.loads(Path(path).read_text(encoding="utf8"))
        repo.content_store = AGFSSpaceBridge(repo.pool, AGFSClient(api_base_url=environment["agfs_url"]),
                                            environment.get("agfs_mount_prefix", "/local"))
    try:
        yield shared_space
    finally:
        if repo.content_store:
            repo.content_store.close(10)


def project_items(repo, ctx):
    store = SQLOutboxStore(pool=repo.pool)
    index = InMemoryVectorIndex()
    projector = OutboxWorker(index, MockEmbedder(), directory_summary_enabled=False)
    with repo.transaction(ctx.account_id, write=False) as cur:
        cur.execute("SELECT event_id,event_type,uri,payload,status FROM outbox_events WHERE account_id=%s AND event_type='UPSERT_CONTEXT' AND status='PENDING'", (ctx.account_id,))
        events = [OutboxEvent(**dict(row)) for row in cur.fetchall()]
    for event in events:
        result = projector.process_event(event)
        assert result.success, result.error_message
        assert result.records_upserted == 2
        store.mark_done(event, event.uri)
    return index


def run_rule(repo, ctx, worker):
    repo.dispatch_source_events(ctx.account_id)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE space_rule_runtime SET next_run_at=NOW() WHERE account_id=%s", (ctx.account_id,))
    repo.reconcile_due_rules(ctx.account_id)
    job = repo.claim_job(ctx.account_id)
    assert job is not None
    worker._execute(job)
    jobs = repo.list_jobs(ctx, "ops")["items"]
    completed = next(item for item in jobs if item["job_id"] == job["job_id"])
    assert completed["state"] == "SUCCEEDED", completed.get("last_error")
    project_items(repo, ctx)
    return completed


def test_source_to_shared_retrieval_and_stable_rule(shared_space):
    repo, ctx, uri, worker, llm, saved = shared_space
    completed = run_rule(repo, ctx, worker)
    assert len(completed["result"]["items"]) == 1
    bob = RequestContext(ctx.account_id, "bob", "", "", "bob-query")
    result = SharedMemoryRetrievalService(repo).search(bob, "connection", ["ops"])
    assert result["total"] == 1
    assert "connection leaks" in result["items"][0]["content"]
    rule = repo.list_rules(ctx, "ops")["items"][0]
    assert rule["rule_rev"] == 1
    assert rule["spec"]["description"] == "Repeatable connection pool troubleshooting steps."
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("SELECT metadata FROM context_nodes WHERE account_id=%s AND owner_space='space:ops'", (ctx.account_id,))
        nodes = cur.fetchall()
        assert len(nodes) == 1
        assert nodes[0]["metadata"]["shared_projection_ready"] is True
        cur.execute("SELECT COUNT(*) AS n FROM space_item_sources WHERE account_id=%s AND source_uri=%s", (ctx.account_id, uri))
        assert cur.fetchone()["n"] == 1


def test_keyword_pages_chinese_items_and_filters_kind(shared_space):
    repo, ctx, source_uri, worker, _, _ = shared_space

    class CatalogLLM:
        def complete_json(self, prompt, schema):
            data = json.loads(prompt.split('\n', 1)[1])
            common = {'action': 'ADD', 'quality_score': 0.95,
                      'source_uris': [source['uri'] for source in data['sources']]}
            return {'operations': [{**common, 'topic': f'pool-{number}', 'abstract': f'数据库运维经验{number}',
                'content': f'排查连接池的第{number}类等待，释放连接并验证恢复。' * 12}
                for number in range(3)]}

    worker.llm = CatalogLLM()
    with repo.transaction(ctx.account_id) as cur:
        cur.execute('UPDATE context_nodes SET content=%s,version=version+1 WHERE uri=%s',
                    ('排查连接池的长事务和连接泄漏，释放连接并验证等待恢复。', source_uri))
    repo.dispatch_source_events(ctx.account_id)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute('UPDATE space_rule_runtime SET next_run_at=NOW() WHERE account_id=%s', (ctx.account_id,))
    repo.reconcile_due_rules(ctx.account_id)
    job = repo.claim_job(ctx.account_id)
    assert job is not None
    worker._execute(job)
    assert next(row for row in repo.list_jobs(ctx, 'ops')['items']
                if row['job_id'] == job['job_id'])['state'] == 'SUCCEEDED'
    project_items(repo, ctx)
    bob = RequestContext(ctx.account_id, 'bob', '', '', 'keyword-pages')
    search = SharedMemoryRetrievalService(repo)
    base = {'query': '连接池', 'space_ids': ['ops'], 'mode': 'keyword', 'top_k': 100}
    all_kinds = search.search(bob, **base, limit=10)
    assert all_kinds['total'] == 3
    assert all(item['kind'] == 'experience' for item in all_kinds['items'])
    listed, list_cursor = [], None
    for _ in range(3):
        page = repo.list_items(bob, 'ops', limit=1, cursor=list_cursor)
        listed.extend(item['item_id'] for item in page['items'])
        list_cursor = page['next_cursor']
    assert list_cursor is None
    assert listed == sorted(item['item_id'] for item in all_kinds['items'])
    first = search.search(bob, **base, kind='experience', limit=2)
    second = search.search(bob, **base, kind='experience', limit=2, cursor=first['next_cursor'])
    assert first['total'] == second['total'] == 3
    assert len(first['items']) == 2 and len(second['items']) == 1
    assert second['next_cursor'] is None
    complete = first['items'] + second['items']
    assert len({item['item_id'] for item in complete}) == 3
    assert all(item['kind'] == 'experience' and '连接池' in item['content'] for item in complete)
    filtered = search.search(bob, **{**base, 'top_k': 1}, kind='experience', limit=1)
    assert len(filtered['items']) == 1 and filtered['items'][0]['kind'] == 'experience'
    traversed, cursor = [], None
    for _ in range(3):
        page = search.search(bob, **base, kind='experience', limit=2, cursor=cursor, max_context_tokens=128)
        traversed.extend(item['item_id'] for item in page['items'])
        cursor = page['next_cursor']
        if cursor is None:
            break
    assert cursor is None
    assert traversed == [item['item_id'] for item in complete]


def test_team_definition_uses_new_authorized_sources_without_revision_change(shared_space):
    repo, ctx, _, worker, _, _ = shared_space
    run_rule(repo, ctx, worker)
    original = repo.list_rules(ctx, 'ops')['items'][0]
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("INSERT INTO cp_agents(account_id,agent_id,owner_user_id) VALUES(%s,'db-agent','alice')", (ctx.account_id,))
    team = repo.list_spaces(ctx, 'ops')['space']
    members = [{'principal': row['principal'], 'role': row['role']} for row in team['members']]
    members.append({'principal': 'agent:db-agent', 'role': 'member'})
    repo.set_members(ctx, 'ops', {'members': members}, expected_rev=team['authz_rev'])
    repo.put_source(ctx, 'ops', 'db-source', {'principal': 'agent:db-agent', 'memory_types': ['case']}, expected_rev=0)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("""INSERT INTO context_nodes(uri,account_id,owner_space,category,context_type,content)
            VALUES(%s,%s,'agent:db-agent','case','MEMORY','Measure acquisition latency after pool recovery')""",
            (f'ctx://{ctx.account_id}/agents/db-agent/memories/case/recovery', ctx.account_id))
    run_rule(repo, ctx, worker)
    bob = RequestContext(ctx.account_id, 'bob', '', '', 'team-definition')
    current = repo.list_rules(bob, 'ops')['items'][0]
    assert current['spec'] == original['spec']
    assert current['spec_hash'] == original['spec_hash']
    assert current['rule_rev'] == original['rule_rev']
    memories = repo.visible_items(bob, ['ops'])
    assert sum(item['source_count'] for item in memories) == 2
    assert any('Measure acquisition latency' in item['content'] for item in memories)


def test_incremental_merge_preserves_rule_and_keep_expiration(shared_space):
    repo, ctx, uri, worker, llm, _ = shared_space
    run_rule(repo, ctx, worker)
    first = repo.visible_items(ctx, ["ops"])[0]
    run_rule(repo, ctx, worker)
    kept = repo.visible_items(ctx, ["ops"])[0]
    assert kept["item_id"] == first["item_id"]
    assert kept["expires_at"] == first["expires_at"]
    assert llm.calls == 1
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE context_nodes SET content=content||' Verify pool recovery after releasing leaked connections',version=version+1,updated_at=NOW() WHERE uri=%s", (uri,))
    run_rule(repo, ctx, worker)
    updated = repo.visible_items(ctx, ["ops"])[0]
    assert "Verify pool recovery" in updated["content"]
    assert updated["rule_rev"] == 1
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("SELECT state,superseded_by FROM space_items WHERE account_id=%s AND item_id=%s", (ctx.account_id, first["item_id"]))
        previous = cur.fetchone()
        assert previous == {"state": "SUPERSEDED", "superseded_by": updated["item_id"]}


def test_system_expiration_and_purge_keep_provenance(shared_space):
    repo, ctx, _, worker, _, _ = shared_space
    run_rule(repo, ctx, worker)
    item = repo.visible_items(ctx, ["ops"])[0]
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE space_items SET expires_at=NOW()-INTERVAL '1 second' WHERE account_id=%s", (ctx.account_id,))
    assert repo.maintain_due_items(ctx.account_id) == 1
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("SELECT state,purge_after FROM space_items WHERE account_id=%s AND item_id=%s", (ctx.account_id, item["item_id"]))
        expired = cur.fetchone()
        assert expired["state"] == "EXPIRED"
        assert expired["purge_after"] > datetime.now(UTC)
        cur.execute("UPDATE space_items SET purge_after=NOW()-INTERVAL '1 second' WHERE account_id=%s", (ctx.account_id,))
    assert repo.maintain_due_items(ctx.account_id) == 1
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("SELECT i.state,n.content FROM space_items i JOIN context_nodes n USING(account_id,uri) WHERE i.account_id=%s", (ctx.account_id,))
        assert cur.fetchone() == {"state": "PURGED", "content": ""}
        cur.execute("SELECT COUNT(*) AS n FROM space_item_sources WHERE account_id=%s", (ctx.account_id,))
        assert cur.fetchone()["n"] == 1


@pytest.mark.parametrize("manual_acl", [False, True])
def test_restored_source_content_publishes_current_version_and_preserves_readers(published_space, manual_acl):
    repo, ctx, source_uri, worker, _, _ = published_space
    versions = []
    bob = RequestContext(ctx.account_id, "bob", "", "", "restored-source")
    for content in ("Connection pool procedure A", "Connection pool procedure B",
                    "Connection pool procedure A", "Connection pool procedure B"):
        if repo.content_store:
            node = ContextNode(source_uri, "MEMORY", "case", 2, "agent:ops-agent", "Connection pool",
                               "Troubleshooting", content)
            repo.content_store.write_node(node, RequestContext(ctx.account_id, "alice", "ops-agent", "", uuid4().hex))
        else:
            with repo.transaction(ctx.account_id) as cur:
                cur.execute("UPDATE context_nodes SET content=%s,version=version+1 WHERE account_id=%s AND uri=%s",
                            (content, ctx.account_id, source_uri))
        completed = run_rule(repo, ctx, worker)
        current = repo.visible_items(ctx, ["ops"])
        assert len(current) == 1
        assert current[0]["content"] == content
        assert completed["result"]["items"] == [{"item_id": current[0]["item_id"],
            "uri": current[0]["uri"], "state": "ACTIVE"}]
        if manual_acl and not versions:
            revision = repo.list_spaces(ctx, "ops")["space"]["authz_rev"]
            repo.set_acl(ctx, "ops", {"item_id": current[0]["item_id"], "mode": "restricted",
                "readers": ["user:bob"]}, expected_rev=revision)
        visible = SharedMemoryRetrievalService(repo).search(bob, "Connection", ["ops"])["items"]
        assert [item["content"] for item in visible] == [content]
        with repo.transaction(ctx.account_id, write=False) as cur:
            cur.execute("SELECT source_content_rev FROM space_item_sources WHERE account_id=%s AND item_id=%s",
                        (ctx.account_id, current[0]["item_id"]))
            contribution = cur.fetchone()
            cur.execute("SELECT version FROM context_nodes WHERE account_id=%s AND uri=%s",
                        (ctx.account_id, source_uri))
            assert contribution["source_content_rev"] == cur.fetchone()["version"]
            if manual_acl:
                cur.execute("SELECT acl_mode,acl_origin FROM space_items WHERE account_id=%s AND item_id=%s",
                            (ctx.account_id, current[0]["item_id"]))
                assert dict(cur.fetchone()) == {"acl_mode": "restricted", "acl_origin": "manual"}
                cur.execute("SELECT principal FROM space_read_acl WHERE account_id=%s AND item_id=%s",
                            (ctx.account_id, current[0]["item_id"]))
                assert cur.fetchall() == [{"principal": "user:bob"}]
            if versions:
                cur.execute("SELECT state,superseded_by FROM space_items WHERE account_id=%s AND item_id=%s",
                            (ctx.account_id, versions[-1]))
                assert dict(cur.fetchone()) == {"state": "SUPERSEDED", "superseded_by": current[0]["item_id"]}
        versions.append(current[0]["item_id"])
    assert len(set(versions)) == len(versions)


def test_text_privacy_generation_and_delegated_retrieval(shared_space):
    repo, ctx, source_uri, worker, _, _ = shared_space
    rule = repo.list_rules(ctx, "ops")["items"][0]
    spec = rule["spec"]
    spec["description"] = "保留连接池故障处理经验，客户联系方式和姓名脱敏。"
    spec["privacy_policy"] = {"redact_terms": ["张三"]}
    repo.save_rule(ctx, "ops", "pool", {"name": "客户排障复盘", "spec": spec}, expected_rev=1, request_id=uuid4().hex)
    source = "客户张三、邮箱zhang@example.com、手机号13812345678。检查连接泄漏并验证连接池恢复。"
    expected = "客户[已遮蔽]、邮箱[邮箱]、手机号[手机号]。检查连接泄漏并验证连接池恢复。"
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE context_nodes SET content=%s,version=version+1 WHERE uri=%s", (source, source_uri))

    class PrivacyLLM(EvidenceLLM):
        def complete_json(self, prompt, schema):
            result = super().complete_json(prompt, schema)
            result["operations"][0].update(abstract=source, topic="客户张三的连接池经验")
            return result

    worker.llm = PrivacyLLM()
    run_rule(repo, ctx, worker)
    delegated = RequestContext(ctx.account_id, "alice", "ops-agent", "", "delegated-query")
    result = SharedMemoryRetrievalService(repo).search(delegated, "连接池", ["ops"], kind="experience")
    assert result["items"][0]["content"] == expected
    assert result["items"][0]["abstract"] == expected
    row = repo.visible_items(ctx, ["ops"])[0]
    assert row["content"] == row["abstract"] == expected
    with repo.transaction(ctx.account_id, write=False) as cur:
        cur.execute("SELECT content,abstract,metadata FROM context_nodes WHERE account_id=%s AND uri=%s", (ctx.account_id, row["uri"]))
        stored = cur.fetchone()
    assert stored["content"] == stored["abstract"] == expected
    assert stored["metadata"]["topic"] == "客户[已遮蔽]的连接池经验"
    assert stored["metadata"]["privacy_redacted"] is True


@pytest.mark.parametrize("left,right,shown_left,shown_right", [("Straße", "Strasse", "[已遮蔽]", "strasse"), ("İ@example.org", "i@example.org", "İ@example.org", "[邮箱]")])
def test_unicode_topics_share_evidence(published_space, left, right, shown_left, shown_right):
    repo, ctx, uri, *_ = published_space
    if repo.content_store:
        node = ContextNode(uri, "MEMORY", "case", 2, "agent:ops-agent", "Pool", "Recovery", "Check pool")
        repo.content_store.write_node(node, RequestContext(ctx.account_id, "alice", "ops-agent", "", uuid4().hex))
    a, b = [i["item_id"] for i in _batch(published_space, [dict(topic=left, content="检查连接"), dict(topic=right, content="检查事务")], terms=["Straße"])]
    rows = _active_topics(published_space)
    assert len({r["evidence_fingerprint"] for r in rows}) == 1
    assert a != b and len({r["topic_key"] for r in rows}) == len({r["metadata"]["topic_identity"] for r in rows}) == 2
    assert {r["item_id"]: (r["metadata"]["topic"], r["content"]) for r in rows} == {a: (shown_left, "检查连接"), b: (shown_right, "检查事务")}
def test_distinct_adds_share_redacted_topic_and_deduplicate_replay(shared_space):
    cases = [("199 0000 0000@example.invalid", "检查连接泄漏"), ("ops@host.199 0000 0000", "检查长事务")]
    first, second, replay = _batch(shared_space, [dict(topic=f"故障复盘 {t}", content=c) for t, c in [*cases, cases[0]]])
    assert replay["item_id"] == first["item_id"] != second["item_id"]
    rows = _active_topics(shared_space)
    assert {r["item_id"]: r["content"] for r in rows} == {first["item_id"]: cases[0][1], second["item_id"]: cases[1][1]}
    assert all(r["metadata"]["topic"] == "故障复盘 [已遮蔽]" for r in rows)
    assert all(t not in json.dumps(r["metadata"]) for r in rows for t, _ in cases)
_CONTACT_TOPIC = "故障复盘 199 0000 0000@example.invalid"
@pytest.fixture
def add_topic(shared_space):
    def publish(topic, *, restrict=False, action="ADD", content=None, legacy=False, plain=False, purge=False, new_window=False, **options):
        if new_window:
            _add_source_window(shared_space)
        [key] = [i["item_id"] for i in _batch(shared_space, [dict(action=action, topic=topic, content=content)], **options)]
        if restrict:
            _restrict(shared_space, key)
        if legacy or plain:
            _make_legacy(shared_space, key, plain=plain)
        if purge:
            _purge_item(shared_space, key)
        return key
    return publish
@pytest.mark.parametrize("topic", ["故障复盘 ops@host.199 0000 0000", "故障复盘 [已遮蔽]"])
def test_add_and_refresh_isolate_topics_with_same_display(shared_space, add_topic, topic):
    (repo, ctx, *_), first, published = shared_space, add_topic(_CONTACT_TOPIC, restrict=True), []
    for _ in range(2):
        published.append(add_topic(topic, change_source=False))
        assert [i["item_id"] for i in repo.visible_items(ctx, ["ops"])] == [published[-1]]
    assert published[0] == published[1]
    assert {r["item_id"]: r["acl_mode"] for r in _active_topics(shared_space)} == {first: "restricted", published[0]: "inherit"}
@pytest.mark.parametrize("keep", [False, True, "keep_first", "add_first", "legacy"])
def test_redacted_add_supersedes_manual_item_in_same_window(shared_space, add_topic, keep):
    first = add_topic(topic := "pool" if keep == "legacy" else _CONTACT_TOPIC, restrict=True, new_window=keep, legacy=keep == "legacy")
    if keep:
        ops = [dict(action="KEEP", item_id=first), dict(action="ADD", topic=topic, source_uris=["source:0"])]
        [second] = [i["item_id"] for i in _batch(shared_space, ops[::-1] if keep == "add_first" else ops, terms=[] if keep in (True, "legacy") else ["leaks"])]
    else:
        second = add_topic(_CONTACT_TOPIC, change_source=True)
    assert {key: (r["state"], r["superseded_by"], r["acl_origin"]) for key, r in _topic_rows(shared_space).items()} == {
        first: ("SUPERSEDED", second, "manual"), second: ("ACTIVE", None, "manual")}
def test_legacy_rename_with_same_evidence(shared_space, add_topic):
    old, new = add_topic("a", legacy=True), add_topic("b", action="UPDATE", content="Review pool", change_source=False)
    rows = _topic_rows(shared_space)
    assert all(rows[old][k] == rows[new][k] for k in ("rule_rev", "evidence_fingerprint"))
    assert new != old and (rows[new]["metadata"]["topic"], rows[new]["content"]) == ("b", "Review pool")
@pytest.mark.parametrize("add_first, change_source", [(x, y) for x in [False, True] for y in [True, False]])
def test_archive_and_add_same_topic(shared_space, add_topic, add_first, change_source):
    ops = [dict(action="ARCHIVE", item_id=(old := add_topic("pool"))), dict(action="ADD", topic="pool")]
    result = _batch(shared_space, ops[::-1] if add_first else ops, change_source=change_source)
    assert (new := result[0 if add_first else 1]["item_id"]) != old
    assert {k: (v["state"], v["superseded_by"]) for k, v in _topic_rows(shared_space).items()} == {old: ("ARCHIVED", None), new: ("ACTIVE", None)}
def test_update_after_reserved_evidence_is_replaced(shared_space):
    _add_source_window(shared_space)
    [old] = _batch(shared_space, [add := dict(action="ADD", topic="pool", source_uris=["source:0", "source:1"])])
    first, second, final = _batch(shared_space, [add, dict(add, source_uris=["source:1"]), dict(add, action="UPDATE", item_id=old["item_id"])], change_source=False)
    assert len(rows := _topic_rows(shared_space)) == 4 and rows[old["item_id"]]["superseded_by"] == final["item_id"]
    assert first["state"] == second["state"] == "SUPERSEDED" and final["state"] == "ACTIVE"
    assert {k: r["state"] for k, r in rows.items()} == {**{i["item_id"]: "SUPERSEDED" for i in (old, first, second)}, final["item_id"]: "ACTIVE"}
@pytest.mark.parametrize("reverse", [False, True])
def test_rename_chain_same_evidence(shared_space, reverse):
    ops = [dict(action="UPDATE", item_id=i["item_id"], topic=t) for i, t in zip(_batch(shared_space, [{"topic": "a"}, {"topic": "b"}]), ("b", "c"))]
    _batch(shared_space, ops[::-1] if reverse else ops, change_source=False)
    assert sorted(r["metadata"]["topic"] for r in _active_topics(shared_space)) == ["b", "c"]
@pytest.mark.parametrize("add_first", [True, False])
def test_legacy_plain_update_and_add(shared_space, add_topic, add_first):
    update, add = dict(action="UPDATE", topic="pool", item_id=(old := add_topic("pool", legacy=True, new_window=True))), dict(action="ADD", topic="pool", source_uris=["source:1"])
    first, last = _batch(shared_space, [add, update] if add_first else [update, add], change_source=False)
    assert (last if add_first else first)["item_id"] == old
    assert {k: (r["state"], r["superseded_by"]) for k, r in _topic_rows(shared_space).items()} == {first["item_id"]: ("SUPERSEDED", last["item_id"]), last["item_id"]: ("ACTIVE", None)}
@pytest.mark.parametrize("action, add_first", [("KEEP", False), ("UPDATE", True), ("UPDATE", False)])
def test_same_topic_repair_batch(shared_space, action, add_first):
    _add_source_window(shared_space)
    add = dict(action="ADD", topic="pool", source_uris=["source:0"])
    [old] = _batch(shared_space, [add if action == "KEEP" else {"topic": "pool"}])
    target = dict(action=action, item_id=old["item_id"], topic="pool", source_uris=["source:1"])
    first, last = _batch(shared_space, [add, target] if add_first else [target, add], terms=["leaks"])
    assert [r["item_id"] for r in _active_topics(shared_space)] == [last["item_id"]]
    if action == "KEEP":
        assert (rows := _topic_rows(shared_space))[old["item_id"]]["superseded_by"] == first["item_id"]
        assert "Check connection [已遮蔽]" in rows[first["item_id"]]["content"]
    else:
        assert (first["state"], last["state"]) == ("SUPERSEDED", "ACTIVE")
def _cross_window_repair(shared_space, topic):
    for suffix in ("", "-z"):
        _add_source_window(shared_space, suffix=suffix)
    [old] = _batch(shared_space, [xy := dict(topic=topic, source_uris=["source:0", "source:1"])])
    add = dict(xy, action="ADD", source_uris=["source:0"], content="Check pool")
    added, reused = _batch(shared_space, [add, dict(xy, action="UPDATE", item_id=old["item_id"])], change_source=False)
    assert reused["item_id"] == (a := old["item_id"]) != (b := added["item_id"])
    assert {r["item_id"]: r["metadata"]["source_window"] for r in _active_topics(shared_space)} == {
        old["item_id"]: digest([x := shared_space[2], x + "-new", x + "-z-new"]), added["item_id"]: digest([x, x + "-new"])}
    _set_topic_metadata(shared_space, b, legacy_aliases=[{"rev": 1, "digest": digest("pool [邮箱]")}])
    return a, b, add, xy
def test_cross_window_reuse_preserves_alias_readers(shared_space):
    a, b, add, xy = _cross_window_repair(shared_space, "pool alice@example.org")
    _restrict(shared_space, a)
    _restrict(shared_space, b, both := ["user:alice", "user:bob"])
    _refresh_source(shared_space, suffix="-new")
    reused, added = _batch(shared_space, [dict(xy, action="UPDATE", item_id=a), dict(add, topic="pool bob@example.org")])
    assert reused["item_id"] == a and _listed_item(shared_space, a)["readers"] == ["user:bob"]
    assert _topic_rows(shared_space)[b]["state"] == "ACTIVE" and _listed_item(shared_space, added["item_id"])["readers"] == both
def test_cross_window_repair_reuses_update_and_keeps_add(shared_space):
    a, b, add, xy = _cross_window_repair(shared_space, "pool")
    _, again = _batch(shared_space, [dict(add, action="UPDATE", item_id=b), dict(xy, action="UPDATE", item_id=a)], change_source=False)
    assert again["item_id"] == a and (rows := _topic_rows(shared_space))[b]["state"] == "ACTIVE" and rows[b]["metadata"]["legacy_aliases"]
    assert "legacy_aliases" not in rows[a]["metadata"]
def _restrict(shared_space, item, readers=("user:bob",)):
    repo, ctx, *_ = shared_space
    repo.set_acl(ctx, "ops", {"item_id": item, "mode": "restricted", "readers": list(readers)}, expected_rev=repo.list_spaces(ctx, "ops")["space"]["authz_rev"], request_id=uuid4().hex)
def _make_legacy(shared_space, first, *, plain=False):
    return _set_topic_metadata(shared_space, first, topic_identity="" if plain else None)
def _set_topic_metadata(shared_space, first, **changes):
    (repo, ctx, *_), node = shared_space, _topic_rows(shared_space)[first]
    metadata = {k: v for k, v in (node["metadata"] | changes).items() if k not in changes or v is not None}
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE context_nodes SET metadata=%s WHERE account_id=%s AND uri=%s", (json.dumps(metadata), ctx.account_id, node["uri"]))
    return first
def _batch(shared_space, operations=None, *, full_job=False, terms=None, change_source=None, **changes):
    repo, ctx, _, worker, *_ = shared_space
    if change_source is not None:
        _refresh_source(shared_space, change=change_source)
    if terms is not None:
        _set_terms(shared_space, terms, **changes)
    class BatchLLM(EvidenceLLM):
        def complete_json(self, prompt, schema):
            existing = json.loads(prompt.split("\n", 1)[1])["existing"]
            if operations is None:
                return {"operations": [dict(action="KEEP", item_id=i["item_id"]) for i in existing]}
            [base] = super().complete_json(prompt, schema)["operations"]
            base["topic"] = existing[0]["topic"] if existing else base["topic"]
            return {"operations": [dict(base, **{k: v for k, v in op.items() if v is not None}) for op in operations]}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(worker, "llm", BatchLLM())
        if operations and all(op.get("action", "ADD") == "ADD" for op in operations):
            snapshot = repo.job_snapshot
            patch.setattr(repo, "job_snapshot", lambda job: dict(snapshot(job), items=[]))
        job = run_rule(repo, ctx, worker)
        return job if full_job else job["result"]["items"]
def _topic_rows(shared_space):
    with shared_space[0].transaction(shared_space[1].account_id, write=False) as cur:
        cur.execute("SELECT i.*,n.content,n.metadata FROM space_items i JOIN context_nodes n USING(account_id,uri) WHERE i.account_id=%s", (shared_space[1].account_id,))
        return {r["item_id"]: r for r in cur.fetchall()}
def _active_topics(shared_space):
    return [r for r in _topic_rows(shared_space).values() if r["state"] == "ACTIVE"]
def _refresh_source(shared_space, *, change=False, suffix=""):
    repo, ctx, uri, *_ = shared_space
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE context_nodes SET content=content||%s,version=version+1 WHERE uri=%s", (" Verify recovery" if change else "", uri + suffix))
@pytest.mark.parametrize("action, topic", [(x, y) for x in ["UPDATE", "MERGE"] for y in ["故障复盘 [邮箱]", "故障复盘 alice@example.org"]])
def test_legacy_replacement_preserves_cross_window_readers(shared_space, add_topic, action, topic):
    add_topic("故障复盘 [邮箱]", restrict=True, legacy=True)
    _check_next_window(shared_space, add_topic, add_topic(topic, action=action, change_source=True), "故障复盘 bob@example.org")
def test_same_window_add_uses_tightened_readers_after_legacy_replacement(shared_space, add_topic):
    _restrict(shared_space, add_topic("故障复盘 [邮箱]", restrict=True, legacy=True), ["user:alice", "user:bob"])
    _restrict(shared_space, add_topic("故障复盘 alice@example.org", change_source=False), ["user:alice"])
    assert _listed_item(shared_space, add_topic("故障复盘 bob@example.org", change_source=False))["readers"] == ["user:alice"]
@pytest.mark.parametrize("policy, inherit", [(x, y) for x in ["append", "by_topic"] for y in [False, True]])
def test_append_refreshes_legacy_plain_topic(shared_space, add_topic, policy, inherit):
    (repo, ctx, *_), first = shared_space, add_topic(topic := "故障复盘", restrict=not inherit, legacy=True, terms=[], merge_policy=policy)
    window = _topic_rows(shared_space)[first]["metadata"]["source_window"]
    with repo.transaction(ctx.account_id) as cur:
        domain = {"mode": "inherit", "readers": []} if inherit else {"mode": "restricted", "readers": ["user:bob"]}
        cur.execute("UPDATE space_items SET topic_key=%s WHERE account_id=%s AND item_id=%s", (digest([topic, domain, window, "experience"]), ctx.account_id, first))
    if inherit:
        _restrict(shared_space, first)
    assert add_topic(topic, change_source=False) == first
    assert [i["item_id"] for i in _active_topics(shared_space)] == [first]
    assert (row := _topic_rows(shared_space)[first])["state"] == "ACTIVE" and row["superseded_by"] is None
    _assert_restricted_items(shared_space, first)
def _purge_item(shared_space, first):
    repo, ctx, *_ = shared_space
    for field in ("expires_at", "purge_after"):
        with repo.transaction(ctx.account_id) as cur:
            cur.execute(f"UPDATE space_items SET {field}=NOW()-INTERVAL '1 second' WHERE account_id=%s AND item_id=%s", (ctx.account_id, first))
        repo.maintain_due_items(ctx.account_id)
    assert _topic_rows(shared_space)[first]["state"] == "PURGED"
@pytest.mark.parametrize("shared_space", [["客户甲"]], indirect=True)
def test_legacy_update_preserves_readers_when_display_unchanged(shared_space, add_topic):
    add_topic("[已遮蔽]", restrict=True, legacy=True)
    _set_terms(shared_space, [])
    _check_next_window(shared_space, add_topic, add_topic("[已遮蔽]", action="UPDATE", change_source=True), "客户甲", checked=True)
@pytest.mark.parametrize("shared_space, new_window", [(["模块甲"], case) for case in [False, True]], indirect=["shared_space"])
def test_legacy_keep_matches_saved_alias_after_display_changes(shared_space, add_topic, new_window):
    add_topic("模块乙", restrict=True, legacy=True)
    current = add_topic("[已遮蔽]", action="KEEP", terms=["模块乙"])
    _add_source_window(shared_space, checked_item=current) if new_window else _refresh_source(shared_space)
    added = add_topic("模块甲")
    assert {r["item_id"]: (r["acl_origin"], r["metadata"]["topic"]) for r in _active_topics(shared_space)} == {current: ("manual", "[已遮蔽]"), added: ("rule", "模块甲")}
@pytest.mark.parametrize("shared_space, topic, origin", [(["模块甲"], *case) for case in [("模块乙", "rule"), ("模块甲", "manual")]], indirect=["shared_space"])
def test_keep_and_add_match_legacy_rule_revision(shared_space, add_topic, topic, origin):
    (repo, ctx, *_), first = shared_space, add_topic("[已遮蔽]", restrict=True, legacy=True)
    _set_terms(shared_space, ["模块乙"])
    job = _batch(shared_space, [{"action": "KEEP", "item_id": first}, {"action": "ADD", "topic": topic}], full_job=True, terms=[])
    [added] = job["result"]["items"]
    with repo.transaction(ctx.account_id, write=False) as cur:
        cur.execute("SELECT snapshot FROM space_jobs WHERE account_id=%s AND job_id=%s", (ctx.account_id, job["job_id"]))
        assert set(cur.fetchone()["snapshot"]["legacy_privacy_policies"]) == {"1"}
    assert {r["item_id"]: (r["metadata"]["topic"], r["acl_origin"]) for r in _active_topics(shared_space)} == {first: ("[已遮蔽]", "manual"), added["item_id"]: (topic, origin)}
@pytest.mark.parametrize("purge,rename", [(False, False), (True, False), (False, True)])
def test_legacy_add_preserves_cross_window_readers_for_another_digest(shared_space, add_topic, purge, rename):
    legacy = add_topic("故障复盘 [邮箱]", restrict=True, legacy=True, purge=purge, new_window=rename)
    replacement = add_topic("故障复盘 alice@example.org", **({"terms": []} if rename else {"change_source": False}))
    assert _topic_rows(shared_space)[legacy]["superseded_by"] == replacement
    if rename:
        update = dict(action="UPDATE", item_id=add_topic("a", terms=[]), topic="故障复盘 alice@example.org", source_uris=["source:0"])
        [updated] = _batch(shared_space, [dict(action="KEEP", item_id=replacement), update], terms=[])
        old, replacement = replacement, updated["item_id"]
        assert (rows := _topic_rows(shared_space))[old]["superseded_by"] == replacement and rows[replacement]["metadata"]["legacy_aliases"] == rows[old]["metadata"]["legacy_aliases"]
    _check_next_window(shared_space, add_topic, replacement, "故障复盘 bob@example.org", suffix="-third" if rename else "", checked=rename)
def test_same_window_add_after_legacy_migration(shared_space, add_topic):
    add_topic("故障复盘 [邮箱]", restrict=True, legacy=True)
    ids = [add_topic(f"故障复盘 {n}@example.org", content=f"Review {n}", change_source=False) for n in ("alice", "bob")]
    assert ids[0] != ids[1]
    _assert_restricted_items(shared_space, ids[1])
    assert {r["item_id"]: r["content"] for r in _active_topics(shared_space) if r["acl_origin"] == "manual"} == {ids[0]: "Review alice", ids[1]: "Review bob"}
def _mark_checked(shared_space, item):
    repo, ctx, *_ = shared_space
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("""UPDATE space_items i SET checked_rule_rev=r.rule_rev FROM space_rules r
            WHERE i.account_id=r.account_id AND i.space_id=r.space_id AND i.rule_id=r.rule_id AND i.account_id=%s AND i.item_id=%s""", (ctx.account_id, item))
def _add_source_window(shared_space, *, checked_item=None, suffix=""):
    repo, ctx, uri, *_ = shared_space
    if checked_item:
        _mark_checked(shared_space, checked_item)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("""INSERT INTO context_nodes(uri,account_id,owner_space,category,context_type,content)
            VALUES(%s,%s,'agent:ops-agent','case','MEMORY','Observe pool recovery')""", (uri + suffix + "-new", ctx.account_id))
def _assert_restricted_items(shared_space, *items):
    bob = RequestContext(shared_space[1].account_id, "bob", "", "", "topic-readers")
    assert {i["item_id"]: i["acl_mode"] for i in shared_space[0].visible_items(bob, ["ops"])} == dict.fromkeys(items, "restricted")
def _check_next_window(shared_space, add_topic, first, topic, *, checked=False, suffix=""):
    _add_source_window(shared_space, checked_item=first if checked else None, suffix=suffix)
    _assert_cross_window_readers(shared_space, first, add_topic(topic))
def _assert_cross_window_readers(shared_space, first, added):
    assert len({r["metadata"]["source_window"] for k, r in _topic_rows(shared_space).items() if k in (first, added) and r["acl_origin"] == "manual"}) == 2
    _assert_restricted_items(shared_space, first, added)
def _set_terms(shared_space, terms, *, checked_item=None, **changes):
    repo, ctx, *_ = shared_space
    spec = dict((rule := repo.list_rules(ctx, "ops")["items"][0])["spec"], privacy_policy={"redact_terms": terms}, **changes)
    repo.save_rule(ctx, "ops", "pool", {"name": "Pool", "spec": spec}, expected_rev=rule["rule_rev"], request_id=uuid4().hex)
    if checked_item:
        _mark_checked(shared_space, checked_item)
@pytest.mark.parametrize("remove, legacy, new_window", [(*case, w) for case in [(False, False), (True, False), (False, True)] for w in [False, True]])
def test_plain_topic_policy_toggle_preserves_readers(shared_space, add_topic, remove, legacy, new_window):
    first = add_topic(topic := "客户甲", restrict=True, plain=legacy, terms=[topic] if remove else None)
    _set_terms(shared_space, [] if remove else [topic])
    if new_window:
        _check_next_window(shared_space, add_topic, first, topic, checked=True)
    else:
        added = add_topic(topic)
        assert _topic_rows(shared_space)[first]["superseded_by"] == added
        _assert_restricted_items(shared_space, added)
@pytest.mark.parametrize("initial, display, terms, raw", [([], "客户甲 [邮箱]", ["客户甲"], "客户甲 alice@example.org"), (["客户甲", "[已遮蔽] 项目乙"], "[已遮蔽]", [], "客户甲 项目乙")])
def test_direct_add_inherits_legacy_readers_after_term_change(shared_space, add_topic, initial, display, terms, raw):
    first = add_topic(display, restrict=True, legacy=True, terms=initial or None)
    _set_terms(shared_space, terms)
    _check_next_window(shared_space, add_topic, first, raw, checked=True)
@pytest.mark.parametrize("purge", [False, True])
def test_direct_add_inherits_readers_from_historical_terms(shared_space, add_topic, purge):
    first = add_topic("[已遮蔽] 项目乙", restrict=True, legacy=True, purge=purge, terms=["客户甲"])
    added = add_topic("客户甲 项目乙", terms=["客户甲", "项目乙"], new_window=True, checked_item=None if purge else first)
    if purge:
        assert _topic_rows(shared_space)[added]["acl_origin"] == "manual"
        _assert_restricted_items(shared_space, added)
    else:
        _assert_cross_window_readers(shared_space, first, added)
def test_renamed_legacy_topic_preserves_cross_window_readers(shared_space, add_topic):
    add_topic("故障复盘 [邮箱]", restrict=True, legacy=True)
    for action, topic in (("ADD", "故障复盘 alice@example.org"), ("UPDATE", "连接池排查")):
        current = add_topic(topic, action=action, content=topic, change_source=True)
    _check_next_window(shared_space, add_topic, current, "连接池排查")
@pytest.mark.parametrize("new_window", [True, False])
def test_contact_add_preserves_literal_legacy_topic(shared_space, add_topic, new_window):
    first, added = add_topic("故障复盘 [已遮蔽]", restrict=True, legacy=True), add_topic(_CONTACT_TOPIC, new_window=new_window, change_source=None if new_window else False)
    assert {k: (r["state"], r["superseded_by"], r["acl_mode"], r["acl_origin"]) for k, r in _topic_rows(shared_space).items()} == {
        first: ("ACTIVE", None, "restricted", "manual"), added: ("ACTIVE", None, "inherit", "rule")}
def test_update_preserves_migrated_alias_across_raw_topics(shared_space, add_topic):
    add_topic("故障复盘 [邮箱]", restrict=True, legacy=True)
    add_topic("故障复盘 a@example.org", action="UPDATE", terms=["模块甲"])
    current = add_topic("故障复盘 b@example.org", action="UPDATE", terms=["模块乙"])
    assert _topic_rows(shared_space)[current]["metadata"]["legacy_aliases"] == [{"rev": 1, "digest": digest("故障复盘 [邮箱]")}]
    _check_next_window(shared_space, add_topic, current, "故障复盘 c@example.org", checked=True)
@pytest.mark.parametrize("shared_space, action", [(["客户甲", "客户乙"], case) for case in [None, "ADD", "UPDATE"]], indirect=["shared_space"])
def test_deduplicated_updates_keep_legacy_readers(shared_space, add_topic, action):
    first, second = add_topic("[已遮蔽] 项目乙", restrict=True, legacy=True), add_topic("客户甲 [已遮蔽]", restrict=True, legacy=True, terms=["项目乙", "项目丙"])
    merged, same = _batch(shared_space, [dict(action="UPDATE", item_id=i, topic="客户甲 项目乙") for i in (first, second)], terms=[])
    assert (current := merged["item_id"]) == same["item_id"]
    if action:
        added = add_topic("客户乙 项目乙", action=action, change_source=True)
        if action == "UPDATE":
            current = added
        else:
            assert added != current
        _assert_restricted_items(shared_space, added)
    assert (row := _topic_rows(shared_space)[current])["state"] == "ACTIVE" and row["superseded_by"] is None
    assert row["metadata"]["legacy_aliases"] == [{"rev": 1, "digest": digest("[已遮蔽] 项目乙")}, {"rev": 2, "digest": digest("客户甲 [已遮蔽]")}]
    if action == "ADD":
        assert add_topic(None, action="ARCHIVE") == current
        current = added
    _check_next_window(shared_space, add_topic, current, "客户甲 项目丙" if action else "客户乙 项目乙")
def test_append_keep_distinguishes_legacy_revisions(shared_space, add_topic):
    for term in ("模块甲", "模块乙"):
        add_topic(term, restrict=True, legacy=True, terms=[term], merge_policy="append")
    first, second = _batch(shared_space, terms=["leaks"])
    assert first["item_id"] != second["item_id"]
@pytest.mark.parametrize("shared_space, legacy", [(["模块乙"], case) for case in [True, False]], indirect=["shared_space"])
def test_legacy_keep_uses_original_alias_for_acl(shared_space, add_topic, legacy):
    rule, manual = _batch(shared_space, [{"topic": "模块甲", "content": "Check leaks"}, {"topic": "模块乙", "content": "Check locks"}])
    if legacy:
        _make_legacy(shared_space, rule["item_id"])
    _restrict(shared_space, _make_legacy(shared_space, manual["item_id"]))
    [updated] = _batch(shared_space, terms=["模块甲"])
    assert ((row := _topic_rows(shared_space)[updated["item_id"]])["metadata"]["topic"], row["acl_origin"], row["acl_mode"]) == ("[已遮蔽]", "rule", "inherit")
@pytest.mark.parametrize("shared_space, action", [(["模块乙"], case) for case in ["UPDATE", "MERGE"]], indirect=["shared_space"])
def test_display_replacement_keeps_stable_topic_acl(shared_space, add_topic, action):
    first, manual = add_topic("模块甲"), add_topic("模块乙", restrict=True, legacy=True, new_window=True)
    updated = add_topic("[已遮蔽]", action=action, terms=["模块甲"], checked_item=manual)
    assert (rows := _topic_rows(shared_space))[first]["superseded_by"] == updated
    assert rows[updated]["metadata"]["topic_identity"] == rows[first]["metadata"]["topic_identity"]
    assert (rows[updated]["acl_origin"], rows[updated]["acl_mode"]) == ("rule", "inherit")
@pytest.mark.parametrize("action, legacy, manual_legacy", [(op, *case) for op in ["KEEP", "UPDATE", "MERGE"] for case in [(False, True), (True, True), (True, False)]])
def test_replacement_inherits_readers_across_windows(shared_space, add_topic, action, legacy, manual_legacy):
    first, manual = add_topic("模块甲", legacy=legacy), add_topic("模块甲", restrict=True, legacy=manual_legacy, new_window=True)
    updated = add_topic(None, action=action, terms=["模块甲"], checked_item=manual)
    assert (rows := _topic_rows(shared_space))[first]["superseded_by"] == updated and rows[updated]["metadata"]["topic"] == "[已遮蔽]"
    _assert_cross_window_readers(shared_space, updated, manual)
@pytest.mark.parametrize("legacy, manual_legacy", [(True, True), (False, True), (True, False)])
def test_second_keep_matches_unmigrated_manual_topic(shared_space, add_topic, legacy, manual_legacy):
    add_topic("模块甲", content="Check leaks", legacy=legacy)
    other = add_topic("模块甲", legacy=manual_legacy, new_window=True)
    current = add_topic(None, action="KEEP", terms=["模块甲"], checked_item=other)
    assert (meta := _topic_rows(shared_space)[current]["metadata"])["topic"] == "[已遮蔽]" and meta["topic_identity"] == digest("模块甲")
    _restrict(shared_space, other)
    _assert_cross_window_readers(shared_space, add_topic(None, action="KEEP", terms=["模块甲", "leaks"], checked_item=other), other)
@pytest.mark.parametrize("shared_space, action, identity, migrated", [(["模块甲"], "KEEP", "empty", False), (["模块甲"], "KEEP", "absent", False), (["模块甲"], "UPDATE", "absent", False),
    (["模块甲"], "KEEP", "digest", False), (["模块甲", "模块乙"], "KEEP", "digest", True)], indirect=["shared_space"])
def test_historical_mask_inherits_manual_readers(shared_space, add_topic, action, identity, migrated):
    other = add_topic("模块甲", legacy=True)
    if migrated:
        other = add_topic("模块乙", change_source=False)
        assert ((row := _topic_rows(shared_space)[other])["acl_origin"], row["acl_mode"]) == ("rule", "inherit")
        assert row["metadata"]["topic_identity"] == digest("模块乙")
        assert {"rev": 1, "digest": digest("[已遮蔽]")} in row["metadata"]["legacy_aliases"]
    first = add_topic("模块甲", content="Check leaks", legacy=identity == "absent", plain=identity == "empty", terms=[], new_window=True, checked_item=other)
    assert _topic_rows(shared_space)[first]["acl_mode"] == "inherit"
    if identity == "digest":
        current = add_topic(None, action="KEEP", terms=["模块甲"], checked_item=other)
        assert {"rev": 1, "digest": digest("[已遮蔽]")} in _topic_rows(shared_space)[current]["metadata"]["legacy_lookup_aliases"]
    _restrict(shared_space, other)
    _assert_cross_window_readers(shared_space, add_topic(None, action=action, terms=["模块甲", "leaks"] if identity == "digest" else ["模块甲"], checked_item=other), other)
@pytest.mark.parametrize("shared_space, legacy, batch", [(["模块甲", "模块乙"], *case) for case in [(False, False), (True, False), (True, True)]], indirect=["shared_space"])
def test_historical_mask_collision_keeps_rule_acl(shared_space, add_topic, legacy, batch):
    (repo, ctx, *_), unrelated = shared_space, add_topic("模块乙", legacy=True) if legacy else add_topic("其他")
    add_topic("模块甲", restrict=True, legacy=True, content="Check leaks", terms=[], new_window=True, checked_item=unrelated)
    updated = add_topic(None, action="KEEP", terms=["模块甲"], checked_item=unrelated)
    assert (meta := _topic_rows(shared_space)[updated]["metadata"])["topic"] == "[已遮蔽]" and meta["legacy_aliases"] == [{"rev": 2, "digest": digest("模块甲")}]
    if legacy:
        assert meta["legacy_lookup_aliases"] == [{"rev": 1, "digest": digest("[已遮蔽]")}]
        [item] = repo.list_items(RequestContext(ctx.account_id, "bob", "", "", "topic-readers"), "ops", item_id=updated)["items"]
        assert (internal := {"topic_identity", "legacy_aliases", "legacy_lookup_aliases"}) <= meta.keys() and internal.isdisjoint(item["metadata"])
    _add_source_window(shared_space, suffix="-new")
    if batch:
        ops = [dict(action="KEEP", item_id=updated), dict(action="ADD", topic="模块乙")]
        refreshed, added = (i["item_id"] for i in _batch(shared_space, ops, terms=["模块甲", "leaks"], checked_item=unrelated))
        assert refreshed != updated
    else:
        added = add_topic("模块乙")
    assert ((row := _topic_rows(shared_space)[added])["acl_origin"], row["acl_mode"]) == ("rule", "inherit")
def test_unicode_acl_isolation_after_redacted_keep(shared_space, add_topic):
    first = add_topic("Strasse", restrict=True)
    assert add_topic(None, action="KEEP", terms=["Strasse"]) != first
    added = add_topic("Straße", new_window=True)
    assert ((row := _topic_rows(shared_space)[added])["acl_origin"], row["acl_mode"]) == ("rule", "inherit")
def test_legacy_keep_preserves_distinct_contents_after_topics_converge(shared_space, add_topic):
    contents = {"客户甲": "检查连接泄漏", "客户乙": "检查长事务"}
    for item in _batch(shared_space, [{"topic": t + " [邮箱]", "content": c} for t, c in contents.items()]):
        _make_legacy(shared_space, item["item_id"])
    first, second = _batch(shared_space, terms=list(contents))
    assert first["item_id"] != second["item_id"]
    assert {r["content"]: r["metadata"]["topic"] for r in _active_topics(shared_space)} == dict.fromkeys(contents.values(), "[已遮蔽] [邮箱]")
def test_add_then_update_preserves_legacy_readers(shared_space, add_topic):
    legacy, add = add_topic("故障复盘 [邮箱]", restrict=True, legacy=True), {"action": "ADD", "topic": "故障复盘 alice@example.org"}
    first, updated = _batch(shared_space, [add, dict(add, action="UPDATE", item_id=legacy)], change_source=False)
    assert first["item_id"] == updated["item_id"]
    _check_next_window(shared_space, add_topic, first["item_id"], "故障复盘 bob@example.org")
@pytest.mark.parametrize("purge", [False, True])
def test_distinct_adds_sharing_legacy_topic_preserve_contents(shared_space, add_topic, purge):
    legacy = add_topic("故障复盘 [邮箱]", restrict=True, legacy=True, purge=purge)
    alice, bob = dict(topic="故障复盘 alice@example.org", content="检查连接泄漏"), dict(topic="故障复盘 bob@example.org", content="检查长事务")
    first, second, replay = [i["item_id"] for i in _batch(shared_space, [alice, bob, alice], change_source=False)]
    assert replay == first != second
    _assert_restricted_items(shared_space, first, second)
    assert ((old := _topic_rows(shared_space)[legacy])["state"], old["superseded_by"]) == ("PURGED" if purge else "SUPERSEDED", first)
    rows = _active_topics(shared_space)
    assert {r["item_id"]: r["content"] for r in rows} == {first: "检查连接泄漏", second: "检查长事务"}
    assert len({r["metadata"]["topic_identity"] for r in rows if r["metadata"].get("topic_identity")}) == 2
@pytest.mark.parametrize("change,batch", [(True, False), (False, False), (True, True)])
def test_rename_intersects_manual_topics(shared_space, change, batch):
    repo, ctx, *_ = shared_space
    _add_source_window(shared_space)
    broad, narrow = _batch(shared_space, [dict(topic="c"), dict(topic="a")] if batch else [dict(topic="a"), dict(topic="b", source_uris=["source:1"])])
    _restrict(shared_space, broad["item_id"], ["user:alice", "user:bob"])
    _restrict(shared_space, narrow["item_id"])
    *_, updated = _batch(shared_space, [dict(action="UPDATE", item_id=i["item_id"], topic="b", content="Review pool") for i in ([narrow, broad] if batch else [broad])], change_source=change)
    [row] = _active_topics(shared_space)
    assert (row["item_id"], row["metadata"]["topic"], row["content"]) == (updated["item_id"], "b", "Review pool")
    _assert_restricted_items(shared_space, row["item_id"])
    assert repo.list_items(ctx, "ops", item_id=row["item_id"])["items"][0]["readers"] == ["user:bob"]
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE spaces SET owner_user_id='bob' WHERE account_id=%s", (ctx.account_id,))
        cur.execute("UPDATE space_members SET role='member' WHERE account_id=%s AND principal='user:alice'", (ctx.account_id,))
    assert repo.visible_items(ctx, ["ops"]) == []
def test_display_update_after_term_removal_inherits_plain_readers(shared_space, add_topic):
    first = add_topic("模块甲", terms=["模块甲"], new_window=True, checked_item=(manual := add_topic("模块甲", plain=True)))
    _restrict(shared_space, manual)
    _refresh_source(shared_space, change=True, suffix="-new")
    updated = add_topic("[已遮蔽]", action="UPDATE", terms=[], checked_item=manual)
    assert (rows := _topic_rows(shared_space))[first]["superseded_by"] == updated
    assert (rows[updated]["acl_origin"], rows[updated]["acl_mode"], _listed_item(shared_space, updated)["readers"]) == ("manual", "restricted", ["user:bob"])
def _listed_item(shared_space, key):
    return shared_space[0].list_items(shared_space[1], "ops", item_id=key)["items"][0]
def test_append_replays_older_restricted_evidence(shared_space, add_topic, monkeypatch):
    repo, ctx, uri, *_ = shared_space
    a, b = add_topic("pool", terms=[], merge_policy="append", restrict=True), add_topic("pool", change_source=True, restrict=True)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE context_nodes SET content=replace(content,' Verify recovery',''),version=version-1 WHERE uri=%s", (uri,))
    snapshot, publish = repo.job_snapshot, repo._publish_plan
    def untargeted(job):
        data = snapshot(job)
        job["snapshot"]["target_revisions"] = []
        return data
    def replay(cur, job, plan, sources, items, *args):
        assert set(items) == {a}
        return publish(cur, job, plan, sources, items, *args)
    monkeypatch.setattr(repo, "job_snapshot", untargeted)
    monkeypatch.setattr(repo, "_publish_plan", replay)
    assert add_topic("pool") == a != b
    assert {r["item_id"] for r in _active_topics(shared_space)} == {a, b}
@pytest.mark.parametrize("add_first,case", [(False, "same"), (True, "same"), (False, "distinct"), (True, "legacy"), (False, "legacy")])
def test_append_add_inherits_renamed_topic_acl(shared_space, add_topic, add_first, case):
    rename, target = ("b", "b") if case == "same" else ("故障复盘 alice@example.org", "故障复盘 bob@example.org")
    old = add_topic(rename if case == "legacy" else "a", restrict=True, new_window=True, terms=[], merge_policy="append")
    if case == "legacy":
        stable, old = old, add_topic("故障复盘 [邮箱]", legacy=True, terms=[])
        _restrict(shared_space, old, ["user:alice", "user:bob"])
    ops = [dict(action="ADD", topic=target, source_uris=["source:1"]), dict(action="UPDATE", item_id=old, topic=rename, source_uris=["source:0"])][::1 if add_first else -1]
    first, second = _batch(shared_space, [dict(action="KEEP", item_id=stable), *ops], terms=[]) if case == "legacy" else _batch(shared_space, ops, change_source=False)
    assert first["item_id"] != second["item_id"]
    for result in (first, second):
        item = _listed_item(shared_space, result["item_id"])
        expected = ("rule", "inherit", []) if case == "distinct" and result is second else ("manual", "restricted", ["user:bob"])
        assert (item["acl_origin"], item["acl_mode"], item["readers"]) == expected
@pytest.mark.parametrize("order,origin", [(o, "manual") for o in ("keep add A", "keep A add", "add A C", "add C A", "keep add phone", "keep phone add")] + [("add A C", "rule"), ("A C add", "rule")])
def test_append_rename_intersects_migrated_alias_readers(shared_space, add_topic, order, origin):
    _, old = add_topic("故障复盘 [邮箱]", legacy=True, new_window=True), add_topic("故障复盘 alice@example.org", change_source=False)
    if origin == "manual":
        _restrict(shared_space, old, ["user:alice", "user:bob"])
    assert (row := _topic_rows(shared_space)[old])["metadata"]["legacy_aliases"] and row["acl_origin"] == origin
    other = add_topic("故障复盘 [手机号]" if "phone" in order else "c" if "C" in order else "b", legacy="phone" in order, restrict=True, terms=[], merge_policy="append")
    ops = dict(keep=dict(action="KEEP", item_id=other), C=dict(action="UPDATE", item_id=other, topic="b"),
               phone=dict(action="UPDATE", item_id=old, topic="故障复盘 13812345678", source_uris=["source:0"]),
               A=dict(action="UPDATE", item_id=old, topic="b", source_uris=["source:0"]),
               add=dict(action="ADD", topic="故障复盘 bob@example.org", source_uris=["source:1"]))
    results = _batch(shared_space, [ops[key] for key in order.split()], terms=[])
    assert _listed_item(shared_space, results[-1 if order.endswith("add") else 0]["item_id"])["readers"] == ["user:bob"]
@pytest.mark.parametrize("policy,order", [(p, o) for p in ("by_topic", "append") for o in (("bob", "alice"), ("alice", "bob"))]
                         + [("append", ("archive", "alice", "bob")), ("append", ("alice", "archive", "bob"))])
def test_auto_replace_intersects_migrated_alias_readers(shared_space, add_topic, order, policy):
    add_topic(alice := "故障复盘 alice@example.org", restrict=True, terms=[], merge_policy=policy)
    _restrict(shared_space, old := add_topic(alice, new_window=True), ["user:alice", "user:bob"])
    _set_topic_metadata(shared_space, old, legacy_aliases=[{"rev": 1, "digest": digest("故障复盘 [邮箱]")}])
    _refresh_source(shared_space, change=policy == "by_topic", suffix="-new")
    results = _batch(shared_space, [dict(action="ARCHIVE", item_id=old) if name == "archive" else dict(action="ADD", topic=f"故障复盘 {name}@example.org") for name in order])
    if "archive" in order:
        assert _topic_rows(shared_space)[old]["state"] == "ARCHIVED"
        assert _listed_item(shared_space, results[order.index("alice")]["item_id"])["readers"] == ["user:bob"]
        assert _listed_item(shared_space, results[-1]["item_id"])["readers"] == ["user:alice", "user:bob"]
        return
    assert [r["state"] for r in results] == ["ACTIVE", "ACTIVE"]
    if policy == "append":
        assert results[order.index("alice")]["item_id"] == old and _listed_item(shared_space, old)["readers"] == ["user:bob"]
    assert _listed_item(shared_space, results[order.index("bob")]["item_id"])["readers"] == ["user:bob"]
def test_same_window_add_intersects_manual_readers_across_windows(shared_space, add_topic):
    _restrict(shared_space, first := add_topic(topic := "模块甲"), ["user:alice", "user:bob"])
    add_topic(topic, new_window=True, restrict=True)
    item = _listed_item(shared_space, add_topic(topic, change_source=True))
    assert _topic_rows(shared_space)[first]["superseded_by"] == item["item_id"]
    assert (item["acl_origin"], item["acl_mode"], item["readers"]) == ("manual", "restricted", ["user:bob"])
def test_batch_rename_prefers_new_digest_over_legacy_alias(shared_space, add_topic, monkeypatch):
    _restrict(shared_space, add_topic("故障复盘 [邮箱]", new_window=True, legacy=True, terms=[], merge_policy="by_topic"), both := ["user:alice", "user:bob"])
    c = add_topic("C", restrict=True, change_source=False)
    repo, snapshot = shared_space[0], shared_space[0].job_snapshot
    monkeypatch.setattr(repo, "job_snapshot", lambda job: dict(data := snapshot(job), items=[i for i in data["items"] if i["item_id"] == c]))
    update = dict(action="UPDATE", item_id=c, topic=(topic := "故障复盘 alice@example.org"), source_uris=["source:0"])
    first, alice, bob = _batch(shared_space, [update, dict(action="ADD", topic=topic, source_uris=["source:1"]), dict(action="ADD", topic="故障复盘 bob@example.org")], terms=[])
    assert first["state"] == "SUPERSEDED" and _listed_item(shared_space, alice["item_id"])["readers"] == ["user:bob"]
    assert _listed_item(shared_space, bob["item_id"])["readers"] == both
def test_only_first_add_inherits_shared_legacy_predecessor(shared_space, add_topic):
    _restrict(shared_space, add_topic("故障复盘 [邮箱]", legacy=True, terms=[], merge_policy="by_topic"), ["user:alice", "user:bob"])
    add_topic(bob := "故障复盘 bob@example.org", restrict=True, new_window=True)
    first, second = _batch(shared_space, [dict(topic="故障复盘 alice@example.org"), dict(topic=bob)], change_source=False)
    assert _listed_item(shared_space, first["item_id"])["readers"] == ["user:alice", "user:bob"]
    assert _listed_item(shared_space, second["item_id"])["readers"] == ["user:bob"]
def test_add_intersects_digest_and_legacy_readers(shared_space, add_topic):
    legacy = add_topic("客户甲 [邮箱]", restrict=True, legacy=True)
    _restrict(shared_space, current := add_topic(topic := "客户甲 alice@example.org", new_window=True), ["user:bob", "user:alice"])
    _add_source_window(shared_space, suffix="-third")
    _assert_restricted_items(shared_space, legacy, current, added := add_topic(topic))
    assert _listed_item(shared_space, added)["readers"] == ["user:bob"]
@pytest.mark.parametrize("remove", [False, True])
def test_legacy_keep_preserves_readers_across_redaction_changes(shared_space, add_topic, remove):
    add_topic("客户甲 [邮箱]", restrict=True, legacy=True)
    current = add_topic("[已遮蔽] [邮箱]", action="KEEP", terms=["客户甲"])
    assert _topic_rows(shared_space)[current]["metadata"]["topic"] == "[已遮蔽] [邮箱]"
    if remove:
        _set_terms(shared_space, [])
    _check_next_window(shared_space, add_topic, current, "客户甲 alice@example.org", checked=True)
@pytest.mark.parametrize("action, term, new_window, returned_topic", [("UPDATE", "客户甲", True, "[已遮蔽] [邮箱]"), ("MERGE", "客户甲", True, "[已遮蔽] [邮箱]"),
    ("UPDATE", "客户甲", True, "客户甲 [邮箱]"), ("MERGE", "客户甲", True, "客户甲 [邮箱]"),
    ("KEEP", "leaks", True, None), ("KEEP", "客户甲", True, None), ("ADD", "客户甲", True, None), ("ADD", "客户甲", False, None)])
def test_rule_redaction_preserves_topic_readers(shared_space, add_topic, action, term, new_window, returned_topic):
    original = add_topic(raw := "客户甲 alice@example.org", restrict=True)
    _set_terms(shared_space, [term])
    current = original if action == "ADD" else add_topic(returned_topic, action=action, change_source=True if action != "KEEP" else None)
    added, rows = add_topic(raw, new_window=new_window), _topic_rows(shared_space)
    if action != "ADD":
        assert rows[original]["superseded_by"] == current
        _assert_cross_window_readers(shared_space, current, added)
    else:
        _assert_restricted_items(shared_space, added)
    if not new_window:
        assert rows[original]["superseded_by"] == added
    metadata = {key: row["metadata"] for key, row in rows.items()}
    assert metadata[original]["topic"] == "客户甲 [邮箱]"
    assert metadata[added]["topic"] == ("客户甲 [邮箱]" if term == "leaks" else "[已遮蔽] [邮箱]")
    assert (key := metadata[original]["topic_identity"]) and key == metadata[current]["topic_identity"] == metadata[added]["topic_identity"]
@pytest.mark.parametrize("raw, display, terms", [(_CONTACT_TOPIC, "故障复盘 199 0000 [邮箱]", []), ("故障复盘 alice@example.org", "故障复盘 [邮箱]", []),
    ("故障复盘 张三", "故障复盘 [已遮蔽]", ["张三"]), ("connection-pool", "connection-pool", []), ("Straße", "strasse", [])])
@pytest.mark.parametrize("new_window", [True, False])
def test_add_inherits_legacy_topic_readers(shared_space, add_topic, raw, display, terms, new_window):
    first, second = add_topic(display, restrict=True, legacy=True, terms=terms or None), add_topic(raw, new_window=new_window, change_source=None if new_window else True)
    assert ((item := _listed_item(shared_space, second))["acl_origin"], item["acl_mode"], item["readers"]) == ("manual", "restricted", ["user:bob"])
    if not new_window:
        assert ((old := _topic_rows(shared_space)[first])["state"], old["superseded_by"]) == ("SUPERSEDED", second)
    _assert_restricted_items(shared_space, *([first, second] if new_window else [second]))
@pytest.mark.parametrize("action", ["UPDATE", "MERGE"])
@pytest.mark.parametrize("raw", [_CONTACT_TOPIC, "项目" * 100], ids=["redacted", "truncated"])
def test_reused_display_topic_preserves_identity_and_readers(shared_space, add_topic, action, raw):
    original, first = add_topic(raw, restrict=True), add_topic(None, action=action, change_source=True)
    assert len(metadata := {key: r["metadata"] for key, r in _topic_rows(shared_space).items()}) == 2
    assert metadata[first]["topic"] == ("故障复盘 [已遮蔽]" if raw == _CONTACT_TOPIC else raw[:170])
    assert metadata[first]["topic_identity"] == metadata[original]["topic_identity"] and metadata[original]["topic_identity"]
    _assert_restricted_items(shared_space, first, add_topic(raw, new_window=True))
def test_literal_marker_keep_isolates_email_acl(shared_space, add_topic):
    add_topic("客户甲[邮箱]", restrict=True)
    _add_source_window(shared_space, checked_item=add_topic(None, action="KEEP", terms=["客户甲"]))
    added = add_topic("客户甲alice@example.org")
    assert ((row := _topic_rows(shared_space)[added])["acl_origin"], row["acl_mode"]) == ("rule", "inherit")
@pytest.mark.parametrize("shared_space, terms, second_keep", [([], [], False), ([], [], True), (["Alice"], ["alice"], False), (["Istanbul"], ["\u0131stanbul"], False)], indirect=["shared_space"])
def test_legacy_keep_matches_equal_privacy_revisions(shared_space, add_topic, terms, second_keep):
    first = add_topic(topic := "[已遮蔽]" if terms else "故障复盘 [邮箱]", legacy=True)
    _set_terms(shared_space, terms, description="Pool recovery", checked_item=first)
    second = add_topic(topic, content="Check leaks", legacy=True, new_window=True)
    assert _topic_rows(shared_space)[second]["acl_mode"] == "inherit"
    _set_terms(shared_space, ["leaks"], checked_item=first)
    if second_keep:
        add_topic(None, action="KEEP")
        _set_terms(shared_space, ["leaks", "Check"], checked_item=first)
    _restrict(shared_space, first)
    _assert_cross_window_readers(shared_space, first, add_topic(None, action="KEEP"))

def test_resource_read_policy_survives_system_replacement(shared_space):
    repo, ctx, uri, worker, _, _ = shared_space
    run_rule(repo, ctx, worker)
    first = repo.visible_items(ctx, ["ops"])[0]
    revision = repo.list_spaces(ctx, "ops")["space"]["authz_rev"]
    repo.set_acl(ctx, "ops", {"item_id": first["item_id"], "mode": "restricted", "readers": ["user:bob"]},
                 expected_rev=revision, request_id=uuid4().hex)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE context_nodes SET content=content||' Measure available connections',version=version+1 WHERE uri=%s", (uri,))
    run_rule(repo, ctx, worker)
    bob = RequestContext(ctx.account_id, "bob", "", "", "restricted-query")
    item = repo.visible_items(bob, ["ops"])[0]
    assert item["acl_origin"] == "manual"
    assert item["acl_mode"] == "restricted"
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("SELECT principal FROM space_read_acl WHERE account_id=%s AND item_id=%s", (ctx.account_id, item["item_id"]))
        assert cur.fetchall() == [{"principal": "user:bob"}]


def test_task_lease_recovery_retains_single_publication(shared_space):
    repo, ctx, _, worker, _, _ = shared_space
    repo.reconcile_due_rules(ctx.account_id)
    original = repo.claim_job(ctx.account_id)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE space_jobs SET lease_until=NOW()-INTERVAL '1 second' WHERE account_id=%s AND job_id=%s", (ctx.account_id, original["job_id"]))
    recovered = repo.claim_job(ctx.account_id)
    assert recovered["job_id"] == original["job_id"]
    assert recovered["attempts"] == 2
    assert recovered["claim_token"] != original["claim_token"]
    worker._execute(recovered)
    project_items(repo, ctx)
    assert len(repo.visible_items(ctx, ["ops"])) == 1
    jobs = repo.list_jobs(ctx, "ops")["items"]
    assert jobs[0]["state"] == "SUCCEEDED"


def test_source_pages_process_101_inputs_and_preserve_all_outputs(shared_space):
    repo, ctx, _, worker, _, _ = shared_space
    with repo.transaction(ctx.account_id) as cur:
        for index in range(100):
            uri = f"ctx://{ctx.account_id}/agents/ops-agent/memories/case/example-{index:03}"
            cur.execute("""INSERT INTO context_nodes(uri,account_id,owner_space,category,context_type,content)
                VALUES(%s,%s,'agent:ops-agent','case','MEMORY',%s)""",
                (uri, ctx.account_id, f"Connection pool troubleshooting evidence {index}"))
    run_rule(repo, ctx, worker)
    run_rule(repo, ctx, worker)
    items = repo.visible_items(ctx, ["ops"])
    assert len(items) == 2
    assert sum(item["source_count"] for item in items) == 101
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("SELECT COUNT(DISTINCT source_uri) AS count FROM space_item_sources WHERE account_id=%s", (ctx.account_id,))
        assert cur.fetchone()["count"] == 101
        cur.execute("SELECT source_after FROM space_rule_runtime WHERE account_id=%s", (ctx.account_id,))
        assert cur.fetchone()["source_after"] == ""


def test_renewed_source_grant_refreshes_existing_provenance(shared_space):
    repo, ctx, _, worker, _, _ = shared_space
    run_rule(repo, ctx, worker)
    original = repo.visible_items(ctx, ["ops"])[0]
    repo.put_source(ctx, "ops", "ops-source", {"principal": "agent:ops-agent", "memory_types": ["case"]},
                    expected_rev=1, request_id=uuid4().hex)
    run_rule(repo, ctx, worker)
    refreshed = repo.visible_items(ctx, ["ops"])[0]
    assert refreshed["item_id"] == original["item_id"]
    assert refreshed["expires_at"] == original["expires_at"]
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("SELECT grant_rev FROM space_item_sources WHERE account_id=%s", (ctx.account_id,))
        assert cur.fetchone()["grant_rev"] == 2


def test_purged_manual_policy_is_inherited_by_new_evidence(shared_space):
    repo, ctx, uri, worker, _, _ = shared_space
    run_rule(repo, ctx, worker)
    first = repo.visible_items(ctx, ["ops"])[0]
    revision = repo.list_spaces(ctx, "ops")["space"]["authz_rev"]
    repo.set_acl(ctx, "ops", {"item_id": first["item_id"], "mode": "restricted", "readers": ["user:bob"]},
                 expected_rev=revision, request_id=uuid4().hex)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE space_items SET expires_at=NOW()-INTERVAL '1 second' WHERE account_id=%s", (ctx.account_id,))
    repo.maintain_due_items(ctx.account_id)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE space_items SET purge_after=NOW()-INTERVAL '1 second' WHERE account_id=%s", (ctx.account_id,))
    repo.maintain_due_items(ctx.account_id)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE context_nodes SET content=content||' Measure pool wait time',version=version+1 WHERE uri=%s", (uri,))
    run_rule(repo, ctx, worker)
    successor = repo.visible_items(ctx, ["ops"])[0]
    assert successor["acl_origin"] == "manual"
    assert successor["acl_mode"] == "restricted"
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("SELECT principal FROM space_read_acl WHERE account_id=%s AND item_id=%s", (ctx.account_id, successor["item_id"]))
        assert cur.fetchall() == [{"principal": "user:bob"}]
        cur.execute("SELECT state,superseded_by FROM space_items WHERE account_id=%s AND item_id=%s", (ctx.account_id, first["item_id"]))
        assert cur.fetchone() == {"state": "PURGED", "superseded_by": successor["item_id"]}


def test_source_contribution_change_recomputes_from_remaining_evidence(shared_space):
    repo, ctx, _, worker, _, _ = shared_space
    repo.put_source(ctx, "ops", "alice-events", {"principal": "user:alice", "memory_types": ["event"]},
                    expected_rev=0, request_id=uuid4().hex)
    rule = repo.list_rules(ctx, "ops")["items"][0]
    spec = rule["spec"]
    spec["memory_types"].append("event")
    repo.save_rule(ctx, "ops", "pool", {"name": "Pool troubleshooting", "spec": spec}, expected_rev=1,
                   request_id=uuid4().hex)
    event_uri = f"ctx://{ctx.account_id}/users/alice/memories/event/connection"
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("""INSERT INTO context_nodes(uri,account_id,owner_space,category,context_type,content)
            VALUES(%s,%s,'user:alice','event','MEMORY','Measure connection wait time after pool recovery')""", (event_uri, ctx.account_id))
    run_rule(repo, ctx, worker)
    current = repo.visible_items(ctx, ["ops"])[0]
    assert current["source_count"] == 2
    repo.put_source(ctx, "ops", "ops-source", {"principal": "agent:ops-agent", "memory_types": ["case"], "state": "PAUSED"},
                    expected_rev=1, request_id=uuid4().hex)
    run_rule(repo, ctx, worker)
    recomputed = repo.visible_items(ctx, ["ops"])[0]
    assert recomputed["content"] == "Measure connection wait time after pool recovery"
    assert recomputed["source_count"] == 1
    assert repo.list_rules(ctx, "ops")["items"][0]["spec"] == spec
    audit = repo.list_audit(ctx, "ops")["items"]
    assert any(entry["action"] == "space.generate" for entry in audit)


def test_new_source_window_inherits_purged_topic_read_policy(shared_space):
    repo, ctx, _, worker, _, _ = shared_space
    run_rule(repo, ctx, worker)
    original = repo.visible_items(ctx, ["ops"])[0]
    revision = repo.list_spaces(ctx, "ops")["space"]["authz_rev"]
    repo.set_acl(ctx, "ops", {"item_id": original["item_id"], "mode": "restricted", "readers": ["user:bob"]},
                 expected_rev=revision, request_id=uuid4().hex)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE space_items SET expires_at=NOW()-INTERVAL '1 second' WHERE account_id=%s", (ctx.account_id,))
    repo.maintain_due_items(ctx.account_id)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE space_items SET purge_after=NOW()-INTERVAL '1 second' WHERE account_id=%s", (ctx.account_id,))
    repo.maintain_due_items(ctx.account_id)
    new_uri = f"ctx://{ctx.account_id}/agents/ops-agent/memories/case/new-pool-observation"
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("""INSERT INTO context_nodes(uri,account_id,owner_space,category,context_type,content)
            VALUES(%s,%s,'agent:ops-agent','case','MEMORY','Measure pool wait time and verify connection recovery')""", (new_uri, ctx.account_id))
    run_rule(repo, ctx, worker)
    current = repo.visible_items(ctx, ["ops"])[0]
    assert current["source_count"] == 1
    assert current["acl_mode"] == "restricted"
    assert current["acl_origin"] == "manual"
    assert current["metadata"]["source_window"] != original["metadata"]["source_window"]
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("SELECT principal FROM space_read_acl WHERE account_id=%s AND item_id=%s", (ctx.account_id, current["item_id"]))
        assert cur.fetchall() == [{"principal": "user:bob"}]
        cur.execute("SELECT state FROM space_items WHERE account_id=%s AND item_id=%s", (ctx.account_id, original["item_id"]))
        assert cur.fetchone()["state"] == "PURGED"


def test_new_source_window_inherits_current_manual_readers_after_replacement(shared_space):
    repo, ctx, source_uri, worker, _, _ = shared_space
    reader_id = "运维:bob@example.com"
    reader = "user:" + reader_id
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("INSERT INTO cp_users(account_id,user_id,role,key) VALUES(%s,%s,'user',%s)",
                    (ctx.account_id, reader_id, uuid4().hex))
    team = repo.list_spaces(ctx, "ops")["space"]
    members = [{"principal": member["principal"], "role": member["role"]} for member in team["members"]]
    repo.set_members(ctx, "ops", {"members": members + [{"principal": reader, "role": "member"}]},
                     expected_rev=team["authz_rev"])
    run_rule(repo, ctx, worker)
    original = repo.visible_items(ctx, ["ops"])[0]
    revision = repo.list_spaces(ctx, "ops")["space"]["authz_rev"]
    repo.set_acl(ctx, "ops", {"item_id": original["item_id"], "mode": "restricted", "readers": ["user:alice"]},
                 expected_rev=revision)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE context_nodes SET content=content||' Verify recovery',version=version+1 WHERE uri=%s", (source_uri,))
    run_rule(repo, ctx, worker)
    successor = repo.visible_items(ctx, ["ops"])[0]
    revision = repo.list_spaces(ctx, "ops")["space"]["authz_rev"]
    repo.set_acl(ctx, "ops", {"item_id": successor["item_id"], "mode": "restricted", "readers": [reader]},
                 expected_rev=revision)
    new_uri = f"ctx://{ctx.account_id}/agents/ops-agent/memories/case/new-observation"
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("""INSERT INTO context_nodes(uri,account_id,owner_space,category,context_type,content)
            VALUES(%s,%s,'agent:ops-agent','case','MEMORY','Observe pool recovery after releasing acquired connections')""",
                    (new_uri, ctx.account_id))
    run_rule(repo, ctx, worker)
    bob = RequestContext(ctx.account_id, reader_id, "", "", "updated-readers")
    result = SharedMemoryRetrievalService(repo).search(bob, "pool", ["ops"])["items"]
    assert len(result) == 2
    new_item = next(item for item in result if "Observe pool recovery" in item["content"])
    with repo.transaction(ctx.account_id, write=False) as cur:
        cur.execute("SELECT principal FROM space_read_acl WHERE account_id=%s AND item_id=%s",
                    (ctx.account_id, new_item["item_id"]))
        assert cur.fetchall() == [{"principal": reader}]


def test_new_source_before_page_cursor_adds_only_new_contribution(shared_space):
    repo, ctx, _, worker, _, _ = shared_space
    with repo.transaction(ctx.account_id) as cur:
        for index in range(100):
            uri = f"ctx://{ctx.account_id}/agents/ops-agent/memories/case/example-{index:03}"
            cur.execute("""INSERT INTO context_nodes(uri,account_id,owner_space,category,context_type,content)
                VALUES(%s,%s,'agent:ops-agent','case','MEMORY',%s)""",
                (uri, ctx.account_id, f"Connection pool troubleshooting evidence {index}"))
    run_rule(repo, ctx, worker)
    run_rule(repo, ctx, worker)
    original = repo.visible_items(ctx, ["ops"])
    assert len(original) == 2
    before_uri = f"ctx://{ctx.account_id}/agents/ops-agent/memories/case/000-new-observation"
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("""INSERT INTO context_nodes(uri,account_id,owner_space,category,context_type,content)
            VALUES(%s,%s,'agent:ops-agent','case','MEMORY','Observe pending connection acquisition requests')""", (before_uri, ctx.account_id))
    run_rule(repo, ctx, worker)
    current = repo.visible_items(ctx, ["ops"])
    assert len(current) == 3
    assert {item["item_id"] for item in original}.issubset({item["item_id"] for item in current})
    assert sum(item["source_count"] for item in current) == 102
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("SELECT source_uri,COUNT(*) AS count FROM space_item_sources WHERE account_id=%s GROUP BY source_uri", (ctx.account_id,))
        counts = cur.fetchall()
        assert len(counts) == 102
        assert {row["count"] for row in counts} == {1}


def test_same_topic_windows_keep_target_policies_and_intersect_new_readers(shared_space):
    repo, ctx, original_uri, worker, _, _ = shared_space
    with repo.transaction(ctx.account_id) as cur:
        for index in range(100):
            uri = f"ctx://{ctx.account_id}/agents/ops-agent/memories/case/example-{index:03}"
            cur.execute("""INSERT INTO context_nodes(uri,account_id,owner_space,category,context_type,content)
                VALUES(%s,%s,'agent:ops-agent','case','MEMORY',%s)""",
                (uri, ctx.account_id, f"Connection pool troubleshooting evidence {index}"))
    run_rule(repo, ctx, worker)
    run_rule(repo, ctx, worker)
    items = repo.visible_items(ctx, ["ops"])
    alice_item = next(item for item in items if item["source_count"] == 100)
    bob_item = next(item for item in items if item["source_count"] == 1)
    for item, reader in ((alice_item, "user:alice"), (bob_item, "user:bob")):
        revision = repo.list_spaces(ctx, "ops")["space"]["authz_rev"]
        repo.set_acl(ctx, "ops", {"item_id": item["item_id"], "mode": "restricted", "readers": [reader]},
                     expected_rev=revision, request_id=uuid4().hex)
    alice_uri = f"ctx://{ctx.account_id}/agents/ops-agent/memories/case/example-000"
    for source_uri, source_count in ((alice_uri, 100), (original_uri, 1)):
        with repo.transaction(ctx.account_id) as cur:
            cur.execute("UPDATE context_nodes SET content=content||' Verify acquired connections',version=version+1 WHERE uri=%s", (source_uri,))
        run_rule(repo, ctx, worker)
        current = next(item for item in repo.visible_items(ctx, ["ops"]) if item["source_count"] == source_count)
        assert current["acl_origin"] == "manual"
        assert current["acl_mode"] == "restricted"
        with repo.transaction(ctx.account_id) as cur:
            cur.execute("SELECT principal FROM space_read_acl WHERE account_id=%s AND item_id=%s", (ctx.account_id, current["item_id"]))
            assert cur.fetchall() == []
    new_uri = f"ctx://{ctx.account_id}/agents/ops-agent/memories/case/000-new-window"
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("""INSERT INTO context_nodes(uri,account_id,owner_space,category,context_type,content)
            VALUES(%s,%s,'agent:ops-agent','case','MEMORY','Observe connection latency after pool recovery')""", (new_uri, ctx.account_id))
    run_rule(repo, ctx, worker)
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("""SELECT i.item_id,i.acl_mode,i.acl_origin FROM space_items i
            JOIN space_item_sources x USING(account_id,space_id,item_id)
            WHERE i.account_id=%s AND i.state='ACTIVE' AND x.source_uri=%s""", (ctx.account_id, new_uri))
        combined = cur.fetchone()
        assert combined["acl_mode"] == "restricted"
        assert combined["acl_origin"] == "manual"
        cur.execute("SELECT COUNT(*) AS count FROM space_read_acl WHERE account_id=%s AND item_id=%s", (ctx.account_id, combined["item_id"]))
        assert cur.fetchone()["count"] == 0


@pytest.mark.parametrize("job_state", ["QUEUED", "RUNNING"])
def test_rule_deletion_settles_jobs_and_system_archives_memory(shared_space, job_state):
    repo, ctx, _, worker, _, _ = shared_space
    run_rule(repo, ctx, worker)
    item = repo.visible_items(ctx, ["ops"])[0]
    definition = repo.list_rules(ctx, "ops")["items"][0]
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("UPDATE space_rule_runtime SET next_run_at=NOW() WHERE account_id=%s", (ctx.account_id,))
    assert repo.reconcile_due_rules(ctx.account_id) == 1
    if job_state == "RUNNING":
        assert repo.claim_job(ctx.account_id)["state"] == "RUNNING"
    with repo.transaction(ctx.account_id, write=False) as cur:
        cur.execute("SELECT job_id FROM space_jobs WHERE account_id=%s AND state=%s", (ctx.account_id, job_state))
        pending_id = cur.fetchone()["job_id"]

    repo.delete_rule(ctx, "ops", "pool", expected_rev=definition["rule_rev"], request_id=uuid4().hex)
    with repo.transaction(ctx.account_id, write=False) as cur:
        cur.execute("SELECT state,claim_token,lease_until FROM space_jobs WHERE account_id=%s AND job_id=%s",
                    (ctx.account_id, pending_id))
        assert dict(cur.fetchone()) == {"state": "SUPERSEDED", "claim_token": None, "lease_until": None}
        cur.execute("""SELECT r.state,r.deleted_at,r.rule_rev,v.spec,v.spec_hash
            FROM space_rules r JOIN space_rule_revisions v USING(account_id,space_id,rule_id,rule_rev)
            WHERE r.account_id=%s AND r.space_id='ops' AND r.rule_id='pool'""", (ctx.account_id,))
        deleted = cur.fetchone()
        assert deleted["state"] == "ARCHIVED"
        assert deleted["deleted_at"] is not None
        assert deleted["rule_rev"] == definition["rule_rev"] + 1
        assert (deleted["spec"], deleted["spec_hash"]) == (definition["spec"], definition["spec_hash"])

    assert repo.maintain_due_items(ctx.account_id) == 1
    with repo.transaction(ctx.account_id, write=False) as cur:
        cur.execute("SELECT state,purge_after FROM space_items WHERE account_id=%s AND item_id=%s",
                    (ctx.account_id, item["item_id"]))
        archived = cur.fetchone()
        assert archived["state"] == "ARCHIVED"
        assert archived["purge_after"] > datetime.now(UTC)
        cur.execute("""SELECT event_id,event_type,uri,payload,status FROM outbox_events
            WHERE account_id=%s AND uri=%s AND event_type='DELETE_CONTEXT'""", (ctx.account_id, item["uri"]))
        event = OutboxEvent(**dict(cur.fetchone()))
        assert set(event.payload["ids_to_delete"]) == {
            IndexRecord.generate_id(item["uri"], 0), IndexRecord.generate_id(item["uri"] + "/content.md", 2)}
    projector = OutboxWorker(InMemoryVectorIndex(), MockEmbedder(), directory_summary_enabled=False)
    projected = projector.process_event(event)
    assert projected.success, projected.error_message
    SQLOutboxStore(pool=repo.pool).mark_done(event, event.uri)


def test_source_deletion_recomputes_and_new_binding_contributes(shared_space):
    repo, ctx, source_uri, worker, _, _ = shared_space
    repo.put_source(ctx, "ops", "alice-events", {"principal": "user:alice", "memory_types": ["event"]},
                    expected_rev=0, request_id=uuid4().hex)
    definition = repo.list_rules(ctx, "ops")["items"][0]
    spec = {**definition["spec"], "memory_types": ["case", "event"]}
    repo.save_rule(ctx, "ops", "pool", {"name": definition["name"], "spec": spec},
                   expected_rev=definition["rule_rev"], request_id=uuid4().hex)
    event_uri = f"ctx://{ctx.account_id}/users/alice/memories/event/connection"
    with repo.transaction(ctx.account_id) as cur:
        cur.execute("""INSERT INTO context_nodes(uri,account_id,owner_space,category,context_type,content)
            VALUES(%s,%s,'user:alice','event','MEMORY','Measure connection wait time after pool recovery')""",
                    (event_uri, ctx.account_id))
    run_rule(repo, ctx, worker)
    assert repo.visible_items(ctx, ["ops"])[0]["source_count"] == 2

    repo.delete_source(ctx, "ops", "ops-source", expected_rev=1, request_id=uuid4().hex)
    run_rule(repo, ctx, worker)
    remaining = repo.visible_items(ctx, ["ops"])[0]
    assert remaining["content"] == "Measure connection wait time after pool recovery"
    assert remaining["source_count"] == 1
    with repo.transaction(ctx.account_id, write=False) as cur:
        cur.execute("""SELECT state,grant_rev,deleted_at FROM space_source_bindings
            WHERE account_id=%s AND space_id='ops' AND binding_id='ops-source'""", (ctx.account_id,))
        deleted = cur.fetchone()
        assert deleted["state"] == "PAUSED"
        assert deleted["grant_rev"] == 2
        assert deleted["deleted_at"] is not None

    repo.put_source(ctx, "ops", "ops-renewed", {"principal": "agent:ops-agent", "memory_types": ["case"]},
                    expected_rev=0, request_id=uuid4().hex)
    run_rule(repo, ctx, worker)
    memories = repo.visible_items(ctx, ["ops"])
    assert sum(item["source_count"] for item in memories) == 2
    renewed = next(item for item in memories if "Check connection leaks" in item["content"])
    with repo.transaction(ctx.account_id, write=False) as cur:
        cur.execute("""SELECT binding_id,grant_rev,source_uri FROM space_item_sources
            WHERE account_id=%s AND space_id='ops' AND item_id=%s ORDER BY source_uri""",
                    (ctx.account_id, renewed["item_id"]))
        assert [dict(row) for row in cur.fetchall()] == [
            {"binding_id": "ops-renewed", "grant_rev": 1, "source_uri": source_uri}]
