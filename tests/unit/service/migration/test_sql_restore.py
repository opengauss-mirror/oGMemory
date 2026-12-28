"""SQL-specific migration constraints and relation mirror write cost."""

import re
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from tests.migration_support import write_described_package as write_package

from service.migration.package import PackageError
from service.migration.storage import SQLStorage
from tests.unit.service.migration.test_engine import Files, archive, node, service


def test_projection_creation_time_follows_target_storage():
    from service.migration.rebuild import records_for_node

    source = node()
    source["metadata"]["_storage_created_at"] = stored = source["updated_at"]
    for sql_storage, expected in [(False, stored), (True, source["created_at"])]:
        records = records_for_node(source, sql_storage=sql_storage)
        assert {r.metadata["node_created_at"] for r in records} == {expected}


def test_shared_agfs_projections_use_sql_creation_time():
    from service.migration.rebuild import Rebuilder, lexical_records

    target = service(Files())
    target.cfg.shared_spaces_enabled = True
    target.cfg.agfs_retrieval_enabled = True
    source = node()
    source["metadata"]["_storage_created_at"] = source["updated_at"]
    inv = MagicMock()
    inv.records.return_value = [source]
    assert target._sql_storage
    for records in (lexical_records(target.cfg, inv), Rebuilder._records(target, inv)):
        assert {r.metadata["node_created_at"] for r in records} == {source["created_at"]}


def sql_target():
    target = service(Files())
    target.cfg.storage_backend = 'sql'
    adapter = SQLStorage.__new__(SQLStorage)
    adapter.conn = MagicMock()
    adapter.check = lambda **kwargs: None
    adapter.records = lambda kind: iter(())
    adapter.description = lambda: {
        'backend': 'sql', 'database_type': 'postgresql', 'database_version': '16',
    }

    @contextmanager
    def factory(cfg):
        yield adapter

    target.adapter_factory = factory
    return target, adapter


def package(tmp_path, field, value, backend="sql"):
    r, a = node(), archive()
    edge = dict(from_uri=r['uri'], to_uri=r['uri'], relation_type='related_to',
                reason='reason', weight=1.0)
    if field == 'text':
        r['content'] = value
    elif field == 'metadata_value':
        r['metadata']['nested'] = [{'value': value}]
    elif field == 'metadata_key':
        r['metadata']['nested'] = [{value: 'value'}]
    elif field == 'message':
        a['messages'] = [{'content': value}]
    elif field == 'archive_metadata':
        a['metadata']['nested'] = [{'value': value}]
    else:
        edge['reason'] = value
    path = tmp_path / 'source.tar.gz'
    write_package(path, {'nodes': [r], 'archives': [a], 'relations': [edge]},
                  source_backend=backend, source_version='test')
    return path


@pytest.mark.parametrize('field', ['text', 'metadata_value', 'metadata_key', 'message',
                                   'archive_metadata', 'reason'])
def test_sql_nul_rejected_before_any_write(tmp_path, field):
    path = package(tmp_path, field, 'a\x00b')
    target, adapter = sql_target()
    for operation in (target.preview, target.import_package):
        with pytest.raises(PackageError, match='SQL target cannot store NUL'):
            operation(path)
        adapter.conn.cursor.assert_not_called()
        adapter.conn.commit.assert_not_called()


@pytest.mark.parametrize('field', ['text', 'metadata_value', 'metadata_key', 'message',
                                   'archive_metadata', 'reason'])
def test_sql_accepts_literal_escape(tmp_path, field, monkeypatch):
    monkeypatch.setattr('service.migration.bundle.check_sql_recovery', lambda *args: None)
    path = package(tmp_path, field, r'a\u0000b')
    target, _ = sql_target()
    target.preview(path)


@pytest.mark.parametrize("field", ["content", "overview"])
def test_vector_free_preview_rejects_nul_in_sql_lexical_projection(tmp_path, field):
    target = service(Files())
    target.cfg.agfs_retrieval_enabled = True
    target.cfg.retrieval_lexical_provider = "opengauss_native"
    record = node()
    record[field] = "visible\x00text"
    path = tmp_path / "lexical.tar.gz"
    write_package(path, {"nodes": [record], "archives": [], "relations": []},
                  source_backend="agfs", source_version="test", vector_backend="none")
    for operation in (target.preview, target.import_package):
        with pytest.raises(PackageError, match="SQL lexical projection: SQL target cannot store NUL"):
            operation(path)


def test_agfs_preserves_nul_archive(tmp_path):
    path = package(tmp_path, 'message', 'a\x00b', backend='agfs')
    target = service(Files())
    target.preview(path)
    assert target.import_package(path)['data']['archives']['count'] == 1


def test_relation_mirrors_once_per_source_across_commits():
    sql = SQLStorage.__new__(SQLStorage)
    sql.conn = MagicMock()
    cursor = sql.conn.cursor.return_value.__enter__.return_value
    tenant = None
    mirrors = {}
    inserts = []

    def commit():
        nonlocal tenant
        tenant = None

    def execute(query, params):
        nonlocal tenant
        if query.startswith("SELECT set_config('app.account_id'"):
            (tenant,) = params
        elif query.startswith('INSERT'):
            assert params[-1] == tenant
            inserts.append(params)
        else:
            assert query == 'UPDATE context_nodes SET relations=%s::jsonb WHERE uri=%s AND account_id=%s'
            payload, uri, account = params
            assert tenant == account
            assert uri not in mirrors
            mirrors[uri] = payload.adapted

    sql.conn.commit.side_effect = commit
    cursor.execute.side_effect = execute
    records = []
    for account, name, count in [('a', 'first', 256), ('a', 'second', 257), ('b', 'third', 1000)]:
        uri = f'ctx://{account}/users/u/memories/preferences/{name}'
        records.extend(dict(from_uri=uri, to_uri=uri, relation_type=f'rel{i:04}',
                            reason='reason', weight=1.0) for i in range(count))
    sql.restore('relations', iter(records))
    assert len(inserts) == len(records)
    assert list(mirrors.values()) == [records[:256], records[256:513], records[513:]]
    assert sql.conn.commit.call_count == len(records) // 256 + 1


@pytest.mark.parametrize('payload', ['text', 'filters', 'metadata', 'model', 'archived',
                                   'disabled', 'unprojected', 'archive'])
def test_agfs_sql_vector_checks_only_projected_strings(tmp_path, payload, monkeypatch):
    from types import SimpleNamespace

    from providers.vector_index.opengauss_index import OpenGaussVectorIndex
    from service.migration.rebuild import Rebuilder
    from tests.unit.service.migration.test_engine import Indexes

    monkeypatch.setattr('service.migration.bundle.check_vector_recovery', lambda _: None)
    row, archived = node(), archive()
    value = 'before\x00after'
    if payload in {'text', 'archived', 'disabled'}:
        row['content'] = value
    if payload == 'filters':
        row['category'] = value
    if payload == 'metadata':
        row['metadata']['who'] = value
    if payload == 'archived':
        row['status'] = 'ARCHIVED'
    if payload == 'disabled':
        row['metadata']['indexing_disabled'] = True
    if payload == 'unprojected':
        row['metadata']['custom'] = value
    if payload == 'archive':
        archived['messages'] = [{'content': value}]
    path = tmp_path / 'source.tar.gz'
    write_package(path, {'nodes': [row], 'archives': [archived], 'relations': []},
                  source_backend='agfs', source_version='test')

    class CheckedIndexes(Indexes):
        validate_records = Rebuilder.validate_records
        _records = Rebuilder._records

        def __init__(self, cfg):
            self.cfg = cfg
            super().__init__(cfg)
            self.vector = OpenGaussVectorIndex.__new__(OpenGaussVectorIndex)
            self.vector.migration_record_count = lambda: 0
            self.vector.check_migration_target = lambda **kw: None
            self.embedder = SimpleNamespace(model=value if payload == 'model' else 'mock')
            self.provider = SimpleNamespace(embedding_dimension=8)

    files = Files()
    target = service(files)
    target.index_factory = CheckedIndexes
    for operation in (target.preview, target.import_package):
        if payload in {'text', 'filters', 'metadata', 'model'}:
            with pytest.raises(PackageError, match='SQL target cannot store NUL'):
                operation(path)
            assert not files.files and not files.directories
        else:
            operation(path)


@pytest.mark.parametrize("operation", ["restore", "merge_nodes", "replace_relations", "backup"])
@pytest.mark.parametrize("failure_stage", ["before_commit", "rejected_commit", "unknown_commit"])
def test_sql_mutations_keep_only_unconfirmed_write_permits(tmp_path, operation, failure_stage):
    from psycopg2 import Error

    from service.migration.executor import ExecutorStore
    from fs.sql_adapter.pool import sql_write_settled
    from service.migration.instance import InstanceMigration
    from service.migration.sql_backup import SQLBackup

    class RejectedCommit(Error):
        pgcode = "23505"

    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.rowcount = 0  # Exercise the merge-to-insert path.
    if failure_stage == "before_commit":
        failure = RuntimeError("statement failed")
        cursor.execute.side_effect = failure
    elif failure_stage == "rejected_commit":
        failure = RejectedCommit("constraint failed at commit")
        conn.commit.side_effect = failure
    else:
        failure = TimeoutError("commit response lost")
        conn.commit.side_effect = failure

    gate = ExecutorStore(tmp_path / "gate.sqlite", "instance")
    gate.enter("task", mode="import")
    gate.start_import("task", "binding")
    gate.set_outcome("task", "modifying")
    migration = InstanceMigration.__new__(InstanceMigration)
    migration.gate = gate
    adapter = SQLStorage.__new__(SQLStorage)
    adapter.conn = conn
    migration._track(adapter, ("merge_nodes", "restore", "replace_relations"), "task",
                     component="sql-content", settled=sql_write_settled)
    record = node()
    with pytest.raises(type(failure)) as caught:
        if operation == "backup":
            scope = lambda: gate.mutation("task", component="sql-restore:content", settled=sql_write_settled)
            cursor.fetchone.return_value = ("PostgreSQL 16.0",)
            backup = SQLBackup(conn, "public", ["context_nodes"], recovery_write_scope=scope)
            backup._restore_prevalidated(tmp_path, {"layout": [], "order": [], "sequences": []})
        elif operation == "restore":
            adapter.restore("nodes", [record])
        elif operation == "merge_nodes":
            adapter.merge_nodes([record])
        else:
            adapter.replace_relations([dict(from_uri=record["uri"], to_uri=record["uri"],
                                            relation_type="related_to", reason="", weight=1.0)])
    assert caught.value is failure
    assert getattr(failure, "sql_rollback_confirmed", False) is (failure_stage == "before_commit")
    assert getattr(failure, "sql_commit_failed", False) is (failure_stage != "before_commit")
    conn.rollback.assert_called_once()

    if failure_stage == "unknown_commit":
        label = "SQL content recovery" if operation == "backup" else f"SQL content {operation}"
        with pytest.raises(TimeoutError) as diagnostic:
            gate.wait_drained("task", 0)
        assert str(diagnostic.value) == f"{label} has no completion acknowledgement"
        with gate._connection() as db:
            assert db.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 1
        assert gate.status("task")["phase"] == "drain"
    else:
        gate.wait_drained("task", 0)


def test_lexical_rebuild_connection_failure_does_not_fence_recovery(tmp_path):
    from unittest.mock import Mock

    from fs.sql_adapter.pool import sql_write_settled
    from providers.lexical_index.sql_index import SQLNativeProjectionStore
    from service.migration.executor import ExecutorStore
    from service.migration.instance import InstanceMigration

    gate = ExecutorStore(tmp_path / "gate.db", "instance")
    gate.enter("import", mode="import")
    gate.start_import("import", "binding")
    gate.set_outcome("import", "modifying")
    migration = InstanceMigration.__new__(InstanceMigration)
    migration.gate = gate
    lexical = SQLNativeProjectionStore.__new__(SQLNativeProjectionStore)
    lexical._closed = lexical._closing = False
    lexical._shared_pool = Mock(get_connection=Mock(side_effect=ConnectionError("unavailable")))
    migration._track(lexical, ("begin_rebuild",), "import", component="lexical", settled=sql_write_settled)

    with pytest.raises(ConnectionError, match="unavailable"):
        lexical.begin_rebuild()
    gate.wait_drained("import", 0)


def sql_reader(monkeypatch, rows, *, dialect="opengauss", mode="A"):
    from psycopg2.extras import Json

    from service.migration.records import ARCHIVE_FIELDS, EDGE_FIELDS, NODE_FIELDS

    target = service(Files())
    target.cfg.storage_backend = "sql"
    target.cfg.sql_dialect = dialect
    target.cfg.sql_connection_string = "synthetic"
    conn = MagicMock()

    probes = {"SELECT version()": (f"{dialect} 6.0",)}
    if dialect == "opengauss":
        probes["SELECT rolsuper OR rolsystemadmin FROM pg_roles WHERE rolname = current_user"] = (True,)
        probes["SHOW sql_compatibility"] = (mode,)
    else:
        probes["SELECT rolsuper FROM pg_roles WHERE rolname = current_user"] = (True,)

    source = rows.copy()
    selects = {}
    for table, fields in (("context_nodes", NODE_FIELDS), ("session_archives", ARCHIVE_FIELDS),
                          ("relation_edges", EDGE_FIELDS)):
        selects[f"SELECT {','.join(fields)} FROM {table}"] = table, fields

    @contextmanager
    def cursor(name=None):
        cur = MagicMock()

        def execute(query, params=None):
            query = " ".join(query.split())
            if query in probes:
                assert params is None
                cur.fetchone.side_effect = [probes[query]]
            elif query in selects:
                assert params is None
                table, fields = selects[query]
                cur.__iter__.return_value = [tuple(rows[table][key] for key in fields)] if table in rows else []
            elif query == (
                "SELECT uri,relations FROM context_nodes WHERE NOT EXISTS (SELECT 1 FROM relation_edges re "
                "WHERE re.from_uri=context_nodes.uri AND re.account_id=context_nodes.account_id)"
            ):
                assert params is None
                assert rows["relation_edges"]["from_uri"] == rows["context_nodes"]["uri"]
                cur.__iter__.return_value = []
            elif query == (
                "SELECT set_config('app.account_id', %s, true), "
                "set_config('app.scope_mode', 'system_worker', true), set_config('app.owner_spaces', '{}', true)"
            ):
                assert params == ("acme",)
            elif insert := re.fullmatch(r"INSERT INTO (\w+)\s*\(([^)]+)\)\s*VALUES\s*\(([^)]+)\)", query):
                table, fields, values = insert.groups()
                assert table in source
                columns = [field.strip() for field in fields.split(",")]
                assert [value.strip() for value in values.split(",")] == ["%s"] * len(columns)
                bound = [value.adapted if isinstance(value, Json) else value for value in params]
                expected = {**source[table], "account_id": "acme"}
                assert sorted(columns) == sorted(expected)
                assert bound == ["" if expected[key] is None else expected[key] for key in columns]
                rows[table] = {
                    key: None if mode == "A" and value == "" else value
                    for key, value in zip(columns, bound, strict=True)
                }
            elif update := re.fullmatch(
                r"UPDATE context_nodes SET relations\s*=\s*"
                r"(?:%s\s*::\s*(?i:jsonb)|(?i:cast)\s*\(\s*%s (?i:as jsonb)\s*\)) WHERE (.+)",
                query,
            ):
                # Unwrap individual equalities before checking for a group around the whole WHERE.
                where = re.sub(r"\(\s*(\w+\s*=\s*%s)\s*\)", r"\1", update.group(1))
                if where.startswith("(") and where.endswith(")"):
                    where = where[1:-1].strip()
                conditions = re.fullmatch(r"(\w+)\s*=\s*%s AND (\w+)\s*=\s*%s", where)
                assert conditions
                edges, *values = params
                assert isinstance(edges, Json)
                predicates = dict(zip(conditions.groups(), values, strict=True))
                assert predicates == {"uri": rows["context_nodes"]["uri"], "account_id": "acme"}
                assert edges.adapted == [dict(source["relation_edges"], reason="")]
                rows["context_nodes"]["relations"] = edges.adapted
            else:
                pytest.fail(f"Unexpected migration SQL: {query}")

        cur.execute.side_effect = execute
        yield cur

    conn.cursor.side_effect = cursor
    monkeypatch.setattr("psycopg2.connect", lambda dsn: conn)
    monkeypatch.setattr("fs.sql_adapter.schema.ensure_schema", lambda *args: None)
    adapter = SQLStorage(target.cfg)
    adapter.check = lambda **kwargs: None

    @contextmanager
    def factory(cfg):
        yield adapter

    target.adapter_factory = factory
    return target, adapter


def test_a_mode_optional_text_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr("service.migration.bundle.check_sql_recovery", lambda *args: None)
    r = dict(node("ARCHIVED"), content=None, abstract=None, overview=None)
    a = dict(archive(), owner_agent_id=None, abstract=None, overview=None)
    edge = dict(from_uri=r["uri"], to_uri=r["uri"], relation_type="related_to", weight=1.0, reason=None)
    rows = {"context_nodes": r, "session_archives": a, "relation_edges": edge}
    target, adapter = sql_reader(monkeypatch, rows)
    path = tmp_path / "a.tar.gz"
    expected = target.export(path)["data"]
    assert target.preview(path)["data"] == expected
    rows.clear()
    assert target.preflight(path)["data"] == expected
    assert target.restore(path)["data"] == expected
    assert rows["context_nodes"]["relations"] == [dict(edge, reason="")]
    assert list(adapter.records("archives")) == [
        dict(archive(), owner_agent_id="", abstract="", overview="")
    ]
    assert list(adapter.records("nodes")) == [dict(r, content="", abstract="", overview="")]
    assert list(adapter.records("relations")) == [dict(edge, reason="")]


@pytest.mark.parametrize("dialect, mode, field, value", [
    ("postgresql", None, "content", None),
    ("opengauss", "PG", "content", None),
    ("opengauss", "A", "owner_space", None),
    ("opengauss", "A", "abstract", False),
])
def test_sql_export_keeps_invalid_values_strict(tmp_path, monkeypatch, dialect, mode, field, value):
    target, _ = sql_reader(monkeypatch, {"context_nodes": dict(node(), **{field: value})},
                           dialect=dialect, mode=mode)
    with pytest.raises(PackageError, match=f"nodes: invalid {field}"):
        target.export(tmp_path / "invalid.tar.gz")


def test_a_mode_does_not_coerce_null_in_package(tmp_path, monkeypatch):
    target, _ = sql_reader(monkeypatch, {})
    with pytest.raises(PackageError, match="nodes: invalid content"):
        target.preflight(package(tmp_path, "text", None))
