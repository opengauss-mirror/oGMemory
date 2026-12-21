from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from fs.sql_adapter.node_scanner import SQLCanonicalNodeScanner
from index.index_record_builder import build_index_records
from server.space_job_repository import SpaceJobRepository
from tests.unit.providers.test_sql_canonical_node_scanner import _Pool


@pytest.mark.parametrize("dict_row", [True, False])
def test_shared_experience_creation_time_matches_backfill(dict_row):
    created = datetime(2026, 1, 1, tzinfo=UTC)
    cur = Mock()
    cur.fetchone.side_effect = [None, {"created_at": created} if dict_row else (created,)]
    spec = {"merge_policy": "by_topic", "output_acl": {"mode": "all", "readers": []},
            "maintenance_policy": {"retention_days": 30}}
    job = {"account_id": "acme", "space_id": "team", "rule_id": "r", "rule_rev": 1,
           "job_id": "j", "snapshot": {"rule": {"spec": spec}, "window": {}}}
    plan = {"topic": "setup", "source_uris": [], "content": "body", "abstract": "summary", "quality_score": 1}
    repo = SpaceJobRepository()
    repo._replace_contributions = Mock()
    uri = repo._publish_plan(cur, job, plan, [], {}, {})["uri"]

    def insert(table):
        return next(c.args for c in cur.execute.call_args_list if c.args[0].startswith(f"INSERT INTO {table}"))

    sql, args = insert("context_nodes")
    assert "RETURNING created_at" in sql
    records = insert("outbox_events")[1][-1].adapted["records"]
    _, account, owner, category, kind, content, abstract, overview, metadata = args
    pool = _Pool([(uri, kind, category, 2, owner, abstract, overview, content, metadata.adapted, created, 1)])
    node, = SQLCanonicalNodeScanner(pool).scan_active_nodes(account_id="acme", owner_spaces=["space:team"], page_size=10)
    live = {r["level"]: r["metadata"]["node_created_at"] for r in records}
    backfill = {r.level: r.metadata["node_created_at"] for r in build_index_records(node)}
    assert live == backfill == {0: created.isoformat(), 2: created.isoformat()}
    filters = dict(space_key="team", authorization_resource_id=uri, state="ACTIVE", content_rev=1,
                   account_id=account, owner_space=owner, context_type=kind, category=category)
    for record in records:
        assert filters.items() <= record["filters"].items()
