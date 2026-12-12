"""Run against a dedicated SQL instance; never modify application tables."""
import os
import uuid

import pytest

from service.migration.package import PackageError


@pytest.mark.integration
def test_sql_recovery_identity_resolves_visible_table_across_search_path():
    from psycopg2 import sql
    from fs.sql_adapter.resource_identity import sql_resource_identity

    dsn = os.environ.get("MIGRATION_TEST_ADMIN_DSN")
    if not dsn:
        pytest.skip("MIGRATION_TEST_ADMIN_DSN is required")
    import psycopg2

    first, second = ("scope_" + uuid.uuid4().hex for _ in range(2))
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            for schema in (first, second):
                cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("CREATE TABLE {}.vectors (id integer)").format(sql.Identifier(second)))
            cur.execute(sql.SQL("SET search_path TO {}, {}").format(sql.Identifier(first), sql.Identifier(second)))
        implicit = sql_resource_identity(conn, ["Vectors"])["tables"]
        explicit = sql_resource_identity(conn, [(second, "vectors")])["tables"]
        assert implicit == explicit
        assert implicit[0]["schema"] == second
    finally:
        conn.rollback()
        conn.close()
from service.migration.sql_backup import SQLBackup

pytestmark = pytest.mark.integration


def test_lexical_generation_sequence_recovery(tmp_path):
    import psycopg2
    from psycopg2 import sql

    dsn = os.environ.get("MIGRATION_TEST_ADMIN_DSN")
    if not dsn:
        pytest.skip("MIGRATION_TEST_ADMIN_DSN is required")
    schema = "lexical_" + uuid.uuid4().hex
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            cur.execute("CREATE TABLE docs (id INTEGER)")
            cur.execute("CREATE SEQUENCE generation_seq")
        conn.commit()
        legacy = SQLBackup(conn, schema, ["docs"])
        backup = SQLBackup(conn, schema, ["docs"], sequences=["generation_seq"])
        old, new = tmp_path / "legacy", tmp_path / "current"
        old_manifest = legacy.capture(old)
        manifest = backup.capture(new)
        with conn.cursor() as cur:
            cur.execute("SELECT nextval('generation_seq')")
        backup.restore(old, old_manifest)
        with pytest.raises(PackageError, match="sequence differs"):
            backup.verify_live(new, manifest)
        with pytest.raises(PackageError, match="sequence scope"):
            backup.restore(new, {**manifest, "sequences": []})
        backup.restore(new, manifest)
        with conn.cursor() as cur:
            cur.execute("SELECT nextval('generation_seq')")
            assert cur.fetchone() == (1,)
            cur.execute("DROP SEQUENCE generation_seq")
            cur.execute("CREATE SEQUENCE generation_seq")
        conn.commit()
        with pytest.raises(PackageError, match="target"):
            backup.restore(new, manifest)
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        conn.commit()
        conn.close()


def test_sql_recovery_preserves_types_sequences_and_neighbor(tmp_path):
    dsn = os.environ.get("MIGRATION_TEST_ADMIN_DSN")
    if not dsn:
        pytest.skip("MIGRATION_TEST_ADMIN_DSN is required")
    import psycopg2
    from psycopg2 import sql

    schema = "recovery_" + uuid.uuid4().hex
    conn = psycopg2.connect(dsn)
    conn.set_client_encoding("UTF8")
    try:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            cur.execute("CREATE TABLE parent (id BIGSERIAL PRIMARY KEY, content TEXT, metadata JSONB, bytes BYTEA, "
                        "created TIMESTAMPTZ, day DATE, local_time TIMESTAMP)")
            cur.execute("SET DateStyle TO 'SQL, DMY'")
            cur.execute("SET TimeZone TO 'Asia/Shanghai'")
            cur.execute("SET extra_float_digits = 0")
            cur.execute("CREATE TABLE child (id INT PRIMARY KEY, parent_id BIGINT REFERENCES parent(id), value DOUBLE PRECISION)")
            cur.execute("CREATE TABLE neighbor (content TEXT)")
            cur.execute("INSERT INTO parent(content,metadata,bytes,created,day,local_time) VALUES(%s,%s,%s,%s,%s,%s)",
                        ("原始\n内容 café", '{"items":[null,1,"中文"]}', psycopg2.Binary(b"\x00\xff"),
                         "2026-04-05T13:42:15+00:00", "2026-04-05", "2026-04-05 13:42:15"))
            cur.execute("INSERT INTO child VALUES(1,1,0.12345678901234567)")
            cur.execute("INSERT INTO neighbor VALUES('untouched')")
        conn.commit()

        with conn.cursor() as cur:
            cur.execute("SELECT float8send(value) FROM child")
            original_float = bytes(cur.fetchone()[0])

        backup = SQLBackup(conn, schema, ["parent", "child"])
        destination = tmp_path / "backup"
        manifest = backup.capture(destination)
        sequence = manifest["sequences"][0]
        with pytest.raises(PackageError, match="SQL sequence scope"):
            backup.restore(destination, {**manifest, "sequences": []})
        for value, called in (
            (sequence["value"] + 1, sequence["called"]),
            (sequence["value"], not sequence["called"]),
        ):
            with conn.cursor() as cur:
                cur.execute("SELECT setval(%s::regclass,%s,%s)", (sequence["sequence"], value, called))
            with pytest.raises(PackageError, match="SQL sequence differs"):
                backup.verify_live(destination, manifest)
        backup.restore(destination, manifest)
        with conn.cursor() as cur:
            cur.execute("DELETE FROM child")
            cur.execute("UPDATE parent SET content='changed'")
            cur.execute("INSERT INTO parent(content) VALUES('imported')")
        conn.commit()
        conn.set_client_encoding("LATIN1")
        try:
            with pytest.raises(PackageError, match="SQL client encoding"):
                backup.restore(destination, manifest)
            with conn.cursor() as cur:
                cur.execute("SELECT content FROM parent ORDER BY id")
                assert cur.fetchall() == [("changed",), ("imported",)]
            conn.rollback()
        finally:
            conn.set_client_encoding(manifest["client_encoding"])
        with conn.cursor() as cur:
            cur.execute("SET DateStyle TO 'SQL, MDY'")
            cur.execute("SET TimeZone TO 'UTC'")
        conn.commit()
        backup.restore(destination, manifest)
        with conn.cursor() as cur:
            cur.execute("SELECT extract(month FROM day), extract(day FROM day), "
                        "extract(month FROM local_time), extract(day FROM local_time), "
                        "extract(hour FROM local_time), extract(epoch FROM created) FROM parent")
            assert cur.fetchone() == (4, 5, 4, 5, 13, 1775396535)
            cur.execute("SHOW DateStyle")
            assert cur.fetchone()[0] == "SQL, MDY"
            cur.execute("SHOW TimeZone")
            assert cur.fetchone()[0] == "UTC"
            cur.execute("SELECT float8send(value) FROM child")
            assert bytes(cur.fetchone()[0]) == original_float
            cur.execute("SHOW extra_float_digits")
            assert cur.fetchone()[0] == "0"
            cur.execute("SELECT content,metadata,bytes FROM parent")
            row = cur.fetchone()
            assert row[0] == "原始\n内容 café" and row[1] == {"items": [None, 1, "中文"]}
            assert bytes(row[2]) == b"\x00\xff"
            cur.execute("SELECT content FROM neighbor")
            assert cur.fetchone()[0] == "untouched"
            cur.execute("INSERT INTO parent(content) VALUES('after restore') RETURNING id")
            assert cur.fetchone()[0] == 2
        conn.commit()
        backup.restore(destination, manifest)
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE parent RENAME TO old_parent")
            cur.execute("CREATE TABLE parent (LIKE old_parent)")
        conn.commit()
        with pytest.raises(PackageError, match="target"):
            backup.restore(destination, manifest)
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        conn.commit()
        conn.close()


@pytest.mark.parametrize('client_encoding', ['UTF8', 'LATIN1'])
@pytest.mark.parametrize('csv_c_long_limit', [2**31 - 1, 2**63 - 1])
def test_sql_recovery_sets_each_account_and_preserves_csv_nulls(tmp_path, monkeypatch, client_encoding, csv_c_long_limit):
    dsn = os.environ.get('MIGRATION_TEST_ADMIN_DSN')
    if not dsn:
        pytest.skip('MIGRATION_TEST_ADMIN_DSN is required')
    import psycopg2
    from psycopg2 import sql

    schema = 'recovery_' + uuid.uuid4().hex
    conn = psycopg2.connect(dsn)
    conn.set_client_encoding(client_encoding)
    import csv
    original_limit = csv.field_size_limit
    def portable_limit(value):
        if value > csv_c_long_limit:
            raise OverflowError('Python int too large to convert to C long')
        return original_limit(value)
    monkeypatch.setattr(csv, 'field_size_limit', portable_limit)
    try:
        with conn.cursor() as cur:
            cur.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
            cur.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
            cur.execute("CREATE TABLE tenant_records (id INT PRIMARY KEY, account_id TEXT NOT NULL, "
                        "content TEXT, optional TEXT, CHECK(account_id=current_setting('app.account_id')))")
            for number, account in enumerate(('alpha', 'beta', 'alpha')):
                cur.execute("SELECT set_config('app.account_id',%s,true)", (account,))
                cur.execute('INSERT INTO tenant_records VALUES(%s,%s,%s,%s)',
                            (number, account, ('café,"quoted"\nsecond line' if client_encoding == 'LATIN1' else '中文,"quoted"\nsecond line'), '' if number else None))
        conn.commit()
        backup = SQLBackup(conn, schema, ['tenant_records'])
        destination = tmp_path / 'backup'
        manifest = backup.capture(destination)
        with conn.cursor() as cur:
            cur.execute('DELETE FROM tenant_records')
        conn.commit()
        from service.migration import sql_backup
        streams = []
        original_spool = sql_backup.tempfile.SpooledTemporaryFile

        def count_account_copy(*args, **kwargs):
            streams.append(1)
            return original_spool(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(sql_backup.tempfile, "SpooledTemporaryFile", count_account_copy)
            backup.restore(destination, manifest)
        assert len(streams) == 2
        with conn.cursor() as cur:
            cur.execute('SELECT account_id,content,optional FROM tenant_records ORDER BY id')
            assert cur.fetchall() == [(account, ('café,"quoted"\nsecond line' if client_encoding == 'LATIN1' else '中文,"quoted"\nsecond line'), '' if number else None)
                                      for number, account in enumerate(('alpha', 'beta', 'alpha'))]
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
        conn.commit()
        conn.close()


def test_shared_source_epoch_and_cleanup_queue_survive_recovery(tmp_path, monkeypatch):
    """Use the real shared-space triggers; recovery must not replay their effects."""
    from pathlib import Path

    dsn = os.environ.get('MIGRATION_TEST_ADMIN_DSN')
    if not dsn:
        pytest.skip('MIGRATION_TEST_ADMIN_DSN is required')
    import psycopg2
    from psycopg2 import sql

    schema = 'recovery_' + uuid.uuid4().hex
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
            cur.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
            cur.execute("CREATE TABLE context_nodes (uri TEXT PRIMARY KEY, account_id TEXT, "
                        "status TEXT, content TEXT, abstract TEXT, overview TEXT, version INT, metadata JSONB)")
            cur.execute('CREATE TABLE relation_edges (id INT)')
            cur.execute('CREATE TABLE edge_projection_jobs (id INT)')
            cur.execute("CREATE TABLE outbox_events (event_id TEXT,event_type TEXT,uri TEXT,account_id TEXT,status TEXT,payload JSONB DEFAULT '{}')")
            for filename, function, trigger in (
                ('server/space_schema.sql', 'ogmemory_space_source_revision', 'ogmemory_space_source_revision'),
                ('server/space_schema.sql', 'ogmemory_queue_agfs_cleanup', 'ogmemory_queue_agfs_cleanup'),
                ('fs/sql_adapter/space_events.sql', 'ogmemory_space_source_changed', 'ogmemory_space_source_change'),
            ):
                source = (Path(__file__).parents[2] / filename).read_text()
                begin = source.index('CREATE OR REPLACE FUNCTION ' + function + '()')
                end = source.index('$$ LANGUAGE plpgsql;', begin) + len('$$ LANGUAGE plpgsql;')
                cur.execute(source[begin:end])
                begin = source.index('CREATE TRIGGER ' + trigger)
                end = source.index('();', begin) + 3
                cur.execute(source[begin:end])
            uri = 'ctx://acme/users/alice/memories/preferences/original'
            cur.execute("INSERT INTO context_nodes VALUES(%s,'acme','ACTIVE','original','','',1,%s)",
                        (uri, '{"agfs_content":{"uri":"' + uri + '"}}'))
        conn.commit()
        backup = SQLBackup(conn, schema, ['context_nodes', 'relation_edges', 'edge_projection_jobs', 'outbox_events'])
        destination = tmp_path / 'backup'
        manifest = backup.capture(destination)
        with conn.cursor() as cur:
            cur.execute('SELECT metadata,version FROM context_nodes')
            original = cur.fetchone()
            cur.execute("UPDATE context_nodes SET content='changed'")
        conn.commit()
        with monkeypatch.context() as patch:
            def failed_copy(*args):
                raise RuntimeError('injected restore failure')
            patch.setattr(backup, '_copy_in', failed_copy)
            with pytest.raises(RuntimeError, match='injected restore failure'):
                backup.restore(destination, manifest)
        with conn.cursor() as cur:
            cur.execute('SELECT content FROM context_nodes')
            assert cur.fetchone()[0] == 'changed'
            cur.execute("SELECT tgenabled FROM pg_trigger WHERE tgrelid='context_nodes'::regclass AND NOT tgisinternal")
            assert all(row[0] == 'O' for row in cur)
        conn.rollback()
        backup.restore(destination, manifest)
        with conn.cursor() as cur:
            cur.execute('SELECT metadata,version FROM context_nodes')
            assert cur.fetchone() == original
            cur.execute('SELECT count(*) FROM outbox_events')
            assert cur.fetchone()[0] == 1  # Only the original SOURCE_CHANGED event.
            cur.execute("SELECT tgenabled FROM pg_trigger WHERE tgname IN "
                        "('ogmemory_space_source_revision','ogmemory_queue_agfs_cleanup') AND tgrelid='context_nodes'::regclass")
            assert [row[0] for row in cur] == ['O', 'O']
            cur.execute("UPDATE context_nodes SET content='after recovery' RETURNING version")
            assert cur.fetchone()[0] == original[1] + 1
        conn.rollback()
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
        conn.commit()
        conn.close()


def test_recovery_rejects_other_sql_cluster_over_unix_socket(tmp_path):
    from contextlib import closing
    from fs.sql_adapter.resource_identity import sql_resource_identity

    source_dsn = os.environ.get("MIGRATION_TEST_SOCKET_A_DSN")
    target_dsn = os.environ.get("MIGRATION_TEST_SOCKET_B_DSN")
    if not (source_dsn and target_dsn):
        pytest.skip("two isolated Unix socket test clusters required")
    import psycopg2

    with closing(psycopg2.connect(source_dsn)) as source, closing(psycopg2.connect(target_dsn)) as target:
        created = []
        try:
            for conn, value in ((source, "source"), (target, "unchanged")):
                with conn.cursor() as cur:
                    cur.execute("SET search_path TO public")
                    cur.execute("SELECT to_regclass('public.recovery_socket_test')")
                    if cur.fetchone()[0] is not None:
                        pytest.skip("recovery_socket_test already exists")
                    cur.execute("CREATE TABLE public.recovery_socket_test (id INT PRIMARY KEY, body TEXT)")
                    cur.execute("INSERT INTO recovery_socket_test VALUES(1,%s)", (value,))
                conn.commit()
                created.append(conn)
            tables = ["recovery_socket_test"]
            source_identity = sql_resource_identity(source, tables)
            target_identity = sql_resource_identity(target, tables)
            legacy_fields = ("database", "database_oid", "schema", "server_address", "tables")
            assert {key: source_identity[key] for key in legacy_fields} == {
                key: target_identity[key] for key in legacy_fields
            }
            assert source_identity["socket_directory"] and target_identity["socket_directory"]
            assert source_identity["cluster"] != target_identity["cluster"]
            destination = tmp_path / "backup"
            manifest = SQLBackup(source, "public", tables).capture(destination)
            with pytest.raises(PackageError, match="recovery target"):
                SQLBackup(target, "public", tables).restore(destination, manifest)
            with target.cursor() as cur:
                cur.execute("SELECT body FROM recovery_socket_test")
                assert cur.fetchall() == [("unchanged",)]
        finally:
            for conn in created:
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute("DROP TABLE public.recovery_socket_test")
                conn.commit()


def test_parent_backup_leaves_unselected_inheritance_child_alone(tmp_path):
    if os.getenv("MIGRATION_TEST_DIALECT") == "opengauss":
        pytest.skip("PostgreSQL table inheritance")
    dsn = os.environ.get("MIGRATION_TEST_ADMIN_DSN")
    if not dsn:
        pytest.skip("MIGRATION_TEST_ADMIN_DSN is required")
    import psycopg2
    from psycopg2 import sql

    schema = "recovery_" + uuid.uuid4().hex
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            cur.execute("CREATE TABLE parent (id integer)")
            cur.execute("CREATE TABLE child () INHERITS (parent)")
            cur.execute("INSERT INTO parent VALUES (1)")
            cur.execute("INSERT INTO child VALUES (2)")
        conn.commit()
        backup = SQLBackup(conn, schema, ["parent"])
        manifest = backup.capture(tmp_path / "sql")
        with conn.cursor() as cur:
            cur.execute("UPDATE ONLY parent SET id=4")
            cur.execute("UPDATE child SET id=3")
        conn.commit()
        with pytest.raises(PackageError, match="COPY format"):
            backup.restore(tmp_path / "sql", dict(manifest, copy_format=2))
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM ONLY parent")
            assert cur.fetchall() == [(4,)]
            cur.execute("SELECT id FROM child")
            assert cur.fetchall() == [(3,)]
        backup.restore(tmp_path / "sql", manifest)
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM ONLY parent")
            assert cur.fetchall() == [(1,)]
            cur.execute("SELECT id FROM child")
            assert cur.fetchall() == [(3,)]
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        conn.commit()
        conn.close()


@pytest.mark.integration
def test_sql_recovery_rejects_a_role_with_filtered_visibility(tmp_path):
    from contextlib import closing

    import psycopg2
    from psycopg2 import sql

    dsn = os.environ.get('MIGRATION_TEST_ADMIN_DSN')
    if not dsn:
        pytest.skip('MIGRATION_TEST_ADMIN_DSN is required')
    schema = 'rls_' + uuid.uuid4().hex
    role = schema + '_owner'
    with closing(psycopg2.connect(dsn)) as conn, conn.cursor() as cur:
        cur.execute("SELECT version()")
        if 'opengauss' in cur.fetchone()[0].lower():
            pytest.skip('This regression exercises PostgreSQL FORCE RLS and COPY')
        try:
            cur.execute(sql.SQL('CREATE ROLE {}').format(sql.Identifier(role)))
            cur.execute(sql.SQL('CREATE SCHEMA {} AUTHORIZATION {}').format(sql.Identifier(schema), sql.Identifier(role)))
            table = sql.Identifier(schema, 'tenant_rows')
            cur.execute(sql.SQL('CREATE TABLE {} (account_id text PRIMARY KEY)').format(table))
            cur.execute(sql.SQL("INSERT INTO {} VALUES ('alpha'), ('beta')").format(table))
            cur.execute(sql.SQL('ALTER TABLE {} OWNER TO {}').format(table, sql.Identifier(role)))
            cur.execute(sql.SQL('ALTER TABLE {} ENABLE ROW LEVEL SECURITY').format(table))
            cur.execute(sql.SQL('ALTER TABLE {} FORCE ROW LEVEL SECURITY').format(table))
            cur.execute(sql.SQL(
                "CREATE POLICY tenant_only ON {} USING (account_id = current_setting('app.account_id', true))"
            ).format(table))
            conn.commit()
            backup = SQLBackup(conn, schema, ['tenant_rows'])
            destination = tmp_path / 'complete'
            manifest = backup.capture(destination)
            assert set((destination / 'table-0.csv').read_text().splitlines()) == {'alpha', 'beta'}
            cur.execute(sql.SQL('SET ROLE {}').format(sql.Identifier(role)))
            conn.commit()
            cur.execute(sql.SQL('SELECT count(*) FROM {}').format(table))
            assert cur.fetchone()[0] == 0
            conn.rollback()
            with pytest.raises(PackageError, match='cannot read all rows of tenant_rows'):
                backup.check_compatibility()
            with pytest.raises(PackageError, match='cannot read all rows of tenant_rows'):
                backup.capture(tmp_path / 'incomplete')
            with pytest.raises(PackageError, match='cannot read all rows of tenant_rows'):
                backup.restore(destination, manifest)
        finally:
            conn.rollback()
            cur.execute('RESET ROLE')
            cur.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(schema)))
            cur.execute(sql.SQL('DROP ROLE IF EXISTS {}').format(sql.Identifier(role)))
            conn.commit()


@pytest.mark.integration
@pytest.mark.parametrize('with_fk', [False, True])
def test_sql_backup_rejects_trace_rows_that_the_enabled_parent_trigger_cannot_restore(tmp_path, with_fk):
    from contextlib import closing

    import psycopg2
    from psycopg2 import sql

    dsn = os.environ.get('MIGRATION_TEST_ADMIN_DSN')
    if not dsn:
        pytest.skip('MIGRATION_TEST_ADMIN_DSN is required')
    schema = 'trace_backup_' + uuid.uuid4().hex
    with closing(psycopg2.connect(dsn)) as conn, conn.cursor() as cur:
        try:
            cur.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
            cur.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
            cur.execute("CREATE TABLE trace_sessions (uri text PRIMARY KEY, account_id text NOT NULL)")
            parent_fk = " REFERENCES trace_sessions(uri)" if with_fk else ""
            cur.execute(f"CREATE TABLE trace_session_events (evidence_uri text{parent_fk}, account_id text NOT NULL)")
            # The older foreign key requires a parent URI but ignores account ownership.
            cur.execute("INSERT INTO trace_sessions VALUES ('trace', 'original')")
            cur.execute("INSERT INTO trace_session_events VALUES ('trace', 'other')")
            cur.execute("""
                CREATE FUNCTION require_visible_trace_parent() RETURNS trigger AS $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM trace_sessions WHERE uri=NEW.evidence_uri
                                   AND account_id=NEW.account_id) THEN
                        RAISE EXCEPTION 'Trace event requires a visible parent trace';
                    END IF;
                    RETURN NEW;
                END
                $$ LANGUAGE plpgsql
            """)
            cur.execute("CREATE TRIGGER require_visible_trace_parent BEFORE INSERT OR UPDATE ON trace_session_events "
                        "FOR EACH ROW EXECUTE PROCEDURE require_visible_trace_parent()")
            conn.commit()
            backup = SQLBackup(conn, schema, ['trace_sessions', 'trace_session_events'])
            with pytest.raises(PackageError, match='without a same-account parent'):
                backup.check_compatibility()
            with pytest.raises(PackageError, match='without a same-account parent'):
                backup.capture(tmp_path / 'invalid')
            cur.execute("UPDATE trace_session_events SET account_id='original'")
            conn.commit()
            backup.check_compatibility()
            manifest = backup.capture(tmp_path / 'valid')
            assert manifest['order'] == ['trace_sessions', 'trace_session_events']
            backup.restore(tmp_path / 'valid', manifest)
        finally:
            conn.rollback()
            cur.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(schema)))
            conn.commit()


@pytest.fixture
def lexical_sequence_schema():
    from contextlib import closing

    import psycopg2
    from psycopg2 import sql

    dsn = os.environ.get("MIGRATION_TEST_ADMIN_DSN")
    if not dsn:
        pytest.skip("MIGRATION_TEST_ADMIN_DSN is required")
    schema = 'seq_scope_' + uuid.uuid4().hex
    with closing(psycopg2.connect(dsn)) as conn, conn.cursor() as cur:
        try:
            cur.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
            cur.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
            cur.execute('CREATE TABLE documents (id int PRIMARY KEY)')
            cur.execute('CREATE SEQUENCE lexical_generation')
            conn.commit()
            yield conn, schema
        finally:
            conn.rollback()
            cur.execute('RESET ROLE')
            cur.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(schema)))
            conn.commit()


def test_lexical_sequence_recovery_requires_read_and_restore_privileges(lexical_sequence_schema):
    from psycopg2 import sql

    conn, schema = lexical_sequence_schema
    role = schema + '_reader'
    with conn.cursor() as cur:
        cur.execute("SELECT version()")
        if 'opengauss' in cur.fetchone()[0].lower():
            pytest.skip('PostgreSQL sequence ACLs')
        try:
            cur.execute(sql.SQL('CREATE ROLE {}').format(sql.Identifier(role)))
            cur.execute(sql.SQL('GRANT USAGE ON SCHEMA {} TO {}').format(sql.Identifier(schema), sql.Identifier(role)))
            cur.execute(sql.SQL('GRANT SELECT, INSERT, DELETE ON documents TO {}').format(sql.Identifier(role)))
            cur.execute(sql.SQL('GRANT USAGE ON SEQUENCE lexical_generation TO {}').format(sql.Identifier(role)))
            conn.commit()
            backup = SQLBackup(conn, schema, ['documents'], sequences=('lexical_generation',))
            for grant_select in (False, True):
                if grant_select:
                    cur.execute(sql.SQL('GRANT SELECT ON SEQUENCE lexical_generation TO {}').format(sql.Identifier(role)))
                cur.execute(sql.SQL('SET ROLE {}').format(sql.Identifier(role)))
                conn.commit()
                with pytest.raises(PackageError, match='requires SELECT and UPDATE on sequence.*lexical_generation'):
                    backup.check_compatibility()
                cur.execute('RESET ROLE')
                conn.commit()
        finally:
            conn.rollback()
            cur.execute('RESET ROLE')
            cur.execute(sql.SQL('DROP OWNED BY {}').format(sql.Identifier(role)))
            cur.execute(sql.SQL('DROP ROLE IF EXISTS {}').format(sql.Identifier(role)))
            conn.commit()


def test_sql_recovery_preflight_rejects_missing_lexical_sequence(lexical_sequence_schema, tmp_path):
    conn, schema = lexical_sequence_schema
    backup = SQLBackup(conn, schema, ['documents'], sequences=('lexical_generation',))
    backup.check_compatibility()
    backup.capture(tmp_path / 'complete')
    with conn, conn.cursor() as cur:
        cur.execute('DROP SEQUENCE lexical_generation')
    with pytest.raises(PackageError, match='cannot read sequence.*lexical_generation'):
        backup.check_compatibility()
