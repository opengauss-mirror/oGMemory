"""Unit tests for MySQLDialect strategy methods, pre-seeded lock stripes, and store wiring."""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from commit import sql_outbox_store
from commit.code_resource_events import build_code_resource_write_event
from commit.outbox_scope import capture_outbox_events
from core.models import ContextNode, RelationEdge, RequestContext
from core.resource_identity import RootBindingError
from fs.sql_adapter import dialect as dmod
from fs.sql_adapter import schema as smod
from fs.sql_adapter import sql_context_fs
from fs.sql_adapter.mysql_dialect import MySQLDialect
from providers.graph_store import sql_graph_store
from providers.relation_store import projection_batch, sql_projection, sql_relation_store
from providers.unified_config import OgMemConfig


class _Cur:
    def __init__(self, responses=None, rowcount=1, *, errors=None, connection=None): self.statements, self.many_calls, self._responses, self._errors, self.rowcount, self.connection = [], [], list(responses or []), list(errors or []), rowcount, connection
    def __enter__(self): return self
    def __exit__(self, *_a): return False
    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        if self._errors and (err := self._errors.pop(0)) is not None:
            raise err
        return self.rowcount
    def executemany(self, sql, params): self.many_calls.append((sql, list(params)))
    def fetchone(self): return self._responses.pop(0) if self._responses else (1,)
    def fetchall(self): return self._responses.pop(0) if self._responses else ()
def _raises(exc, match, fn):
    with pytest.raises(exc, match=match):
        fn()
def _conn(cur): return SimpleNamespace(cursor=lambda: cur, commit=lambda: None, rollback=lambda: None, close=lambda: None)
def _cm(val): return contextmanager(lambda: (yield val))()
def _new(cls, **attrs):
    inst = object.__new__(cls)
    vars(inst).update(attrs)
    return inst
def test_mysql_dialect_locks_timeout_cas_and_expressions():
    d, cur = dmod.resolve_sql_dialect("mysql"), _Cur()
    d.apply_schema(cur, "")
    sqls, active, sc, lc = [s for s, _ in cur.statements], SimpleNamespace(open=True, server_status=0x0001, ping=lambda reconnect=False: None, get_autocommit=lambda: False, cursor=lambda: _Cur()), _Cur([(1,), (1,), (1,)]), _Cur([(200,), (4095,)])
    for prev in (12345, 0):
        tc = _Cur([(prev,)])
        with pytest.raises(RuntimeError, match="boom"), d.statement_timeout(tc, 30000):
            raise RuntimeError("boom")
        assert tc.statements == [("SELECT @@SESSION.max_execution_time", None), ("SET SESSION max_execution_time = %s", (30000,)), ("SET SESSION max_execution_time = %s", (prev,))]
    cas_kw, cas_ok, cas_miss, ctrl, merged = dict(account_id="a", uri="ctx://a/n", version=2, created_at="2026-12-07T08:00:00Z", field="dreaming_review", new_value={"ok": True}, expected_value={"ok": True}), _Cur([(1,)], rowcount=0), _Cur([None], rowcount=0), d.json_extract_text("metadata", "a\nb\tc\"d\\e%s"), d.json_merge_top_level("metadata", "%s")
    assert isinstance(d, MySQLDialect) and d.driver_name == "pymysql" and not d.supports_batch_claim and not d.capabilities.supports_transactional_ddl and not dmod.migration_dialect_supported("mysql") and d.capabilities.xact_lock_stripe_count == 4096 and dmod.resolve_sql_dialect("postgresql").capabilities.xact_lock_stripe_count is None and dmod.infer_sql_dialect_from_dsn("mysql://root:pw@127.0.0.1:3306/ogmem") == "mysql" and dmod.dialect_from_server_version("8.0.46", driver_name="pymysql").name == "mysql" and all(d.validate_connection(_Cur([(v,)])) is None for v in ("8.0.17", "8.0.46", "8.4.3-commercial")) and sqls[0].startswith("SELECT GET_LOCK") and sqls[-1].startswith("SELECT RELEASE_LOCK") and sqls[1:-6] == smod.split_mysql_schema_statements() and all("information_schema.columns" in q for q in sqls[-6:-4]) and all("information_schema.statistics" in q for q in sqls[-4:-2]) and "INSERT IGNORE INTO ogmem_xact_locks" in sqls[-2] and d.try_session_lock(sc, 42) and d.verify_session_lock(sc, 42) and d.release_session_lock(sc, 42) is None and d.xact_lock_slot(131) == d.xact_lock_slot(4227) == 131 and d.xact_lock_slot(-1) == 4095 and d.try_xact_lock(lc, 200) and d.acquire_xact_lock(lc, -1) is None and not d.try_xact_lock(_Cur(errors=[Exception(3572, "NOWAIT")]), 200) and lc.statements == [("SELECT lock_key FROM ogmem_xact_locks WHERE lock_key = %s FOR UPDATE NOWAIT", (200,)), ("SELECT lock_key FROM ogmem_xact_locks WHERE lock_key = %s FOR UPDATE", (4095,))] and d.update_dreaming_metadata_cas(cas_ok, **cas_kw) == 1 and cas_ok.statements[0][0].endswith("FOR UPDATE") and cas_ok.statements[1][0].startswith("UPDATE context_nodes") and d.update_dreaming_metadata_cas(cas_miss, **cas_kw) == 0 and len(cas_miss.statements) == 1 and d.quote_ident("key") == "`key`" and d.in_clause("uri", []) == ("1 = 0", ()) and d.not_in_clause("status", []) == ("1 = 1", ()) and d.tuple_in_clause(("a", "b"), [(1, 2)]) == ("(a, b) IN ((%s, %s))", (1, 2)) and "CONVERT(X'" in ctrl and "%" not in ctrl and "COLLATE utf8mb4_0900_bin" in ctrl and bytes.fromhex(ctrl.split("CONVERT(X'", 1)[1].split("'", 1)[0]).decode("utf-8") == '$."a\\nb\\tc\\"d\\\\e%s"' and merged.count("%s") == 1 and "JSON_QUOTE(ks.k)" in merged and "JSON_MERGE_PATCH" not in merged and all("mutation_batch_key IS NULL OR" in dmod.resolve_sql_dialect(dn).edge_projection_claimable_sql() for dn in ("mysql", "postgresql", "opengauss")) and "IS_FREE_LOCK(CONCAT('ogmem:', mutation_batch_key))" in d.edge_projection_claimable_sql() and d.fixed_interval_ago(5, "minutes") == "DATE_SUB(NOW(6), INTERVAL 5 MINUTE)" and d.fixed_interval_ahead(2, "milliseconds") == "DATE_ADD(NOW(6), INTERVAL 2000 MICROSECOND)" and all(_raises(exc, pat, fn) is None for exc, pat, fn in ((RuntimeError, r"MySQL 8\.0\.17\+", lambda: d.validate_connection(_Cur([("5.7.44",)]))), (RuntimeError, r"MySQL 8\.0\.17\+", lambda: d.validate_connection(_Cur([("10.11.6-MariaDB",)]))), (RuntimeError, "schema lock", lambda: d.apply_schema(_Cur([(0,)]), "")), (RuntimeError, "idle connection", lambda: smod.ensure_schema(active, "mysql")), (RuntimeError, "idle connection", lambda: d.apply_control_plane_schema(active, "")), (RuntimeError, "apply_schema", lambda: d.try_xact_lock(_Cur([None]), 200)), (RuntimeError, "apply_schema", lambda: d.acquire_xact_lock(_Cur([None]), 200)), (ValueError, "column", lambda: d.tuple_in_clause((), [(1,)])), (ValueError, "column count", lambda: d.tuple_in_clause(("a", "b"), [(1,)])), (ValueError, "Unsupported SQL interval unit", lambda: d.fixed_interval_ago(1, "1 SECOND; DROP TABLE context_nodes")), (ValueError, "Invalid SQL interval amount", lambda: d.fixed_interval_ago(True, "seconds"))))
def test_mysql_dml_code_sync_guards_and_store_wiring(monkeypatch):
    d, cur, now, connected, mv = MySQLDialect(), _Cur(rowcount=1), datetime.now(UTC), [], _Cur([(("ctx://a/src", 3), ("ctx://a/src/k", 4))], rowcount=1)
    vals, q_from, q_to = ("ctx://a/u/m/p", "a", "user:u", "profile", "MEMORY", 2, "c", "ab", "ov", SimpleNamespace(adapted=[{"from_uri": "ctx://a/1"}]), SimpleNamespace(adapted={"k": "v"}), 1, "2026-12-07T08:00:00Z"), 'ctx://a/users/u/memories/cat/a"b', "ctx://a/users/u/memories/cat/c"
    rw, pg_rw, og_rw, noop_rw, ev_cur, mpool = _Cur([(("ctx://a/n", json.dumps([{"from_uri": q_from, "to_uri": q_from + "/late"}])),)]), _Cur(), _Cur([(("ctx://a/n", json.dumps([{"from_uri": q_from, "to_uri": q_from + "/late"}])),)]), _Cur(), _Cur(), SimpleNamespace(sql_dialect=d, connection_string="mysql://u:p@127.0.0.1/db")
    rw_kw = dict(from_uri=q_from, to_uri=q_to, from_prefix=q_from + "/", to_prefix=q_to + "/", json_wrapper=json.dumps, account_id="acct_1")
    for dn, target_cur in (("mysql", rw), ("postgresql", pg_rw), ("opengauss", og_rw)):
        dmod.resolve_sql_dialect(dn).rewrite_moved_relations(target_cur, **rw_kw, moved_uris=[q_from]) or dmod.resolve_sql_dialect(dn).rewrite_moved_relations(noop_rw, **rw_kw, moved_uris=[])
    d.replace_trace_session_events(ev_cur, "acct", "ctx://e", [{"k": 1}, {"k": 2}])
    assert d.write_context_node(cur, vals, create_only=True) and "INSERT IGNORE" not in cur.statements[-1][0] and cur.statements[-1][1][9] == '[{"from_uri": "ctx://a/1"}]' and not d.write_context_node(_Cur(errors=[Exception(1062, "Dup")]), vals, create_only=True) and d.write_context_node(cur, vals, create_only=False) and "AS new_row" not in cur.statements[-1][0] and d.move_context_nodes_returning(mv, account_id="a", from_uri="ctx://a/src", to_uri="ctx://a/dst", from_prefix="ctx://a/src/", to_prefix="ctx://a/dst/") == {"ctx://a/dst": 3, "ctx://a/dst/k": 4} and "uri IN (%s)" in mv.statements[-1][0] and "LIKE" not in mv.statements[-1][0] and "JSON_SEARCH(" in rw.statements[0][0] and json.loads(rw.statements[1][1][0]) == [{"from_uri": q_to, "to_uri": q_from + "/late"}] and "ANY(%s::text[])" in pg_rw.statements[0][0] and "EXISTS (" in pg_rw.statements[0][0] and json.loads(og_rw.statements[1][1][0]) == [{"from_uri": q_to, "to_uri": q_from + "/late"}] and not noop_rw.statements and [r[2] for r in ev_cur.many_calls[0][1]] == [1, 2]
    assert all(_raises(exc, pat, fn) is None for exc, pat, fn in ((Exception, "Data too long", lambda: d.write_context_node(_Cur(errors=[Exception(1406, "Data too long")]), vals, create_only=True)), (ValueError, "descendant", lambda: d.move_context_nodes_returning(cur, account_id="a", from_uri="ctx://a/src", to_uri="ctx://a/src/inside", from_prefix="ctx://a/src/", to_prefix="ctx://a/src/inside/")), (ValueError, "account_id", lambda: d.rewrite_moved_relations(cur, from_uri="u1", to_uri="u2", from_prefix="u1/", to_prefix="u2/", json_wrapper=None)), (ValueError, "PostgreSQL/openGauss", lambda: sql_graph_store.SQLGraphStore(pool=mpool)), (ValueError, "does not support MySQL", lambda: OgMemConfig(vector_db_type="opengauss", opengauss_connection_string="mysql://u:p@127.0.0.1/db"))))
    ctx, rc, fp, wc, cc, rn, up = RequestContext(account_id="a", user_id="u", agent_id="ag", session_id="s", trace_id="t"), _Cur([(12345,), (("a",),), (("ctx://a/h/1",),), (12345,), (("ctx://a/s/1", "user:u", '{"k":1}', 1, now),)]), "a" * 64, _Cur([(1,), ('{}',)]), _Cur([(1,), None, (1,), (), (1,)], rowcount=1), _Cur([()]), _Cur(rowcount=1)
    monkeypatch.setattr(d.driver, "connect", lambda dsn, **kw: connected.append(dsn) or _conn(_Cur([(1,), (1,)])))
    monkeypatch.setattr(sql_context_fs, "Json", None)
    monkeypatch.setattr(sql_context_fs, "_HAS_PSYCOPG2", False)
    fs = _new(sql_context_fs.SQLContextFS, _connection_string="mysql://u:p@127.0.0.1/db", _sql_dialect=d, _get_connection=lambda: _conn(rc), _return_connection=lambda c: None, _write_transaction=lambda _ctx: _cm(_conn(cc)), _node_read_cursor=lambda _ctx: _cm(rn))
    assert all(_new(cls, _connection_string="mysql://u:p@127.0.0.1/db", _sql_dialect=d)._create_connection() is not None for cls in (sql_context_fs.SQLContextFS, sql_relation_store.SQLRelationStore)) and len(connected) == 2 and fs.recovery_account_ids() == ["a"] and fs.find_archive_uri("arch-1", ctx) == "ctx://a/h/1" and fs.scan_session_recovery("a")[0][0]["metadata"] == {"k": 1} and rc.statements.count(("SET SESSION max_execution_time = %s", (12345,))) == 2 and all("set_config" not in s and "->>" not in s for s, _ in rc.statements)
    fs._get_connection = lambda: _conn(wc)
    binding, curi, node = fs.reserve_code_workspace_root_binding(ctx=ctx, root_slug="repo", root_fingerprint=fp), "ctx://a/resources/chunk-a", ContextNode(uri="ctx://a/n", context_type="MEMORY", category="cat", level=2, owner_space="sp", content="c", abstract="", overview="")
    saved, cnode, trig, rel, pc, upd_ep, ec, pb, seen, rc2 = wc.statements[-1][1][0], ContextNode(uri=curi, context_type="RESOURCE", category="resources", level=2, owner_space="account:a", content="x=1", abstract="a", overview="o", metadata={"resource_type": "code"}), _Cur([(json.dumps({"uri": "ctx://a/n", "event_ids": ["ev1"]}),)]), _new(sql_relation_store.SQLRelationStore, _sql_dialect=d, _edge_projection_profile_id="prof-1"), _Cur([(1, 2, "target text"), ("old", "t", 1, 2, "v2", "prof-1")]), _new(sql_projection.SQLEdgeProjectionStore, _sql_dialect=d, _claimed_accounts={}, _claimed_tokens={}), _Cur([(("e1", "u1", "u2", "rel", "r", "txt", 1, 1),)]), _Cur([(None,), (1,), (1,)]), [], _Cur([(wc.statements[-1][1][0],), ("not-json",)])
    fs._get_connection, upd_ep._connection_transaction = lambda: _conn(rc2), lambda **kw: _cm(_conn(ec))
    with fs.tool_output_mutation_lock("ctx://a/users/u/memories/n1", ctx), projection_batch.graph_projection_batch(SimpleNamespace(sql_dialect=d, dialect="mysql", raw=SimpleNamespace(open=True, cursor=lambda: pb, commit=lambda: None, rollback=lambda: None), poison_reason=None, borrowed=0, ensure_owned=lambda: None, check_active=lambda: None, call=lambda fn, *a, **kw: fn(*a, **kw))):
        pass
    @capture_outbox_events
    def _run_cap():
        with fs._capture_node_trigger_events(trig, node, False) as refs:
            return refs
    c, live = SimpleNamespace(host="127.0.0.1", port=3306, cursor=lambda: _Cur([("db-host", 3306, "ogmem", "root@localhost")])), SimpleNamespace(open=True, _read_timeout=30.0, _write_timeout=30.0, _sock=SimpleNamespace(gettimeout=lambda: 30.0, settimeout=lambda v: seen.append(v)), cursor=lambda: _Cur([(1,)]), rollback=lambda: None, close=lambda: None)
    assert isinstance(saved, str) and binding[1:] == ("repo", fp) and fs.read_code_workspace_root_binding(ctx=ctx, root_fingerprint=fp) == binding and _raises(RootBindingError, "invalid", lambda: fs.read_code_workspace_root_binding(ctx=ctx, root_fingerprint=fp)) is None and all("SET LOCAL" not in s and "pg_advisory" not in s for s, _ in wc.statements + rc2.statements) and fs.write_node_with_outbox(cnode, ctx, build_code_resource_write_event(cnode)) is None and fs.archive_node("ctx://a/users/u/memories/n1", ctx) is None and fs.read_nodes(["ctx://a/users/u/memories/n1", "ctx://a/users/u/memories/n2"], ctx) is not None and fs._execute_write(up, node, "a", 1, False, [{"from_uri": "ctx://a/n", "to_uri": "ctx://a/m"}], {"x": 1}, 2, "2026-12-07T08:00:00Z") is None and fs.delete_nodes_with_outbox([curi], ctx, [sql_outbox_store.SQLOutboxStore.build_delete_event(curi)]) == 1 and any("ogmem_xact_locks" in s for s, _ in cc.statements) and all("pg_advisory" not in s and "ANY(" not in s and "jsonb_typeof" not in s and "jsonb_set" not in s for s, _ in cc.statements) and "uri IN (%s, %s)" in rn.statements[0][0] and isinstance(up.statements[-1][1][3], str) and _run_cap() == [("ctx://a/n", "ev1")] and trig.statements[0][0] == "SET @ogmemory_node_write_events = NULL" and rel._enqueue_edge_projection(pc, RelationEdge(from_uri="ctx://a/users/u/memories/n1", to_uri="ctx://a/users/u/memories/n2", relation_type="rel", weight=0.9, reason="r"), ctx) is not None and isinstance(pc.statements[-1][1][3], str) and next(s for s, _ in pc.statements if s.startswith("UPDATE edge_projection_jobs")).index("next_retry_at=") < next(s for s, _ in pc.statements if s.startswith("UPDATE edge_projection_jobs")).index("status='PENDING'") and len(upd_ep.claim_pending("a", 10)) == 1 and all("pg_locks" not in s and "::bigint" not in s and "ANY(" not in s and "edge_projection_jobs j" not in s for s, _ in ec.statements) and any("SET @ogmem_graph_projection_batch_key = %s" in s for s, _ in pb.statements) and d.schema_target(c, c, in_transaction=False).cache_key == ("mysql", ("tcp", "db-host", 3306), "ogmem", "root@localhost") and d.is_connection_alive(live) and seen == [3.0, 30.0] and live._read_timeout == 30.0


def test_mysql_dialect_relaxes_legacy_feedback_not_null_columns():
    from fs.sql_adapter.mysql_dialect import _FEEDBACK_NULLABLE_COLUMNS

    d = MySQLDialect()
    legacy = _Cur([[("feedback_log", "session_id"), ("feedback_log", "run_id"), ("feedback_revocations", "session_id")]])
    d._migrate_feedback_nullable_columns(legacy)
    query = legacy.statements[0][0]
    assert all(f"('{tbl}', '{col}')" in query for tbl, col in _FEEDBACK_NULLABLE_COLUMNS)
    alters = [s for s, _ in legacy.statements[1:]]
    assert alters == [
        "ALTER TABLE feedback_log MODIFY COLUMN session_id VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NULL",
        "ALTER TABLE feedback_log MODIFY COLUMN run_id VARCHAR(191) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NULL",
        "ALTER TABLE feedback_revocations MODIFY COLUMN session_id VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NULL",
    ]
    current = _Cur([[]])
    d._migrate_feedback_nullable_columns(current)
    assert len(current.statements) == 1


def test_mysql_dialect_widens_legacy_owner_space_columns():
    d = MySQLDialect()
    legacy = _Cur([[("trace_events",), ("trace_sessions",)]])
    d._widen_owner_space_columns(legacy)
    assert [s for s, _ in legacy.statements[1:]] == [
        "ALTER TABLE trace_events MODIFY COLUMN owner_space VARCHAR(191) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL",
        "ALTER TABLE trace_sessions MODIFY COLUMN owner_space VARCHAR(191) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL",
    ]
    current = _Cur([[]])
    d._widen_owner_space_columns(current)
    assert len(current.statements) == 1
