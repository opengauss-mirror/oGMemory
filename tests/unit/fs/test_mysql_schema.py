"""Structural contract tests for the canonical MySQL 8.0+ DDL schema."""

from __future__ import annotations

import re
from pathlib import Path

_SQL_DIR = Path(__file__).resolve().parents[3] / "fs" / "sql_adapter"
_PG_SCHEMA = (_SQL_DIR / "db_schema.sql").read_text(encoding="utf-8")
_MYSQL_SCHEMA = (_SQL_DIR / "db_schema_mysql.sql").read_text(encoding="utf-8")

_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?([a-zA-Z_][a-zA-Z0-9_]*)`?",
    re.IGNORECASE,
)


def _strip_sql_comments(sql: str) -> str:
    return "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))


def _requires_mysql_parity(table: str) -> bool:
    return not table.startswith("billing_")


def test_mysql_schema_covers_shared_canonical_tables():
    pg_tables = set(_CREATE_TABLE_RE.findall(_strip_sql_comments(_PG_SCHEMA)))
    mysql_tables = set(_CREATE_TABLE_RE.findall(_strip_sql_comments(_MYSQL_SCHEMA)))
    missing = {table for table in pg_tables - mysql_tables if _requires_mysql_parity(table)}
    assert not missing, f"MySQL schema missing tables: {sorted(missing)}"
    assert "ogmem_xact_locks" in mysql_tables


def test_mysql_schema_has_no_postgresql_only_constructs():
    for forbidden in (
        "JSONB",
        "TIMESTAMPTZ",
        "BIGSERIAL",
        "DO $$",
        "ENABLE ROW LEVEL SECURITY",
        "CREATE SEQUENCE",
        "CREATE POLICY",
        "varchar_pattern_ops",
        "CREATE INDEX IF NOT EXISTS",
    ):
        assert forbidden not in _MYSQL_SCHEMA


def test_mysql_schema_uses_innodb_utf8mb4_0900_bin_and_control_plane_markers():
    assert "MySQL 8.0.17+" in _MYSQL_SCHEMA
    assert "-- BEGIN CONTROL PLANE" in _MYSQL_SCHEMA
    assert "-- END CONTROL PLANE" in _MYSQL_SCHEMA
    cp_section = _MYSQL_SCHEMA.split("-- BEGIN CONTROL PLANE", 1)[1].split("-- END CONTROL PLANE", 1)[0]
    assert set(_CREATE_TABLE_RE.findall(cp_section)) == {
        "cp_accounts",
        "cp_users",
        "cp_agents",
        "cp_audit_logs",
    }
    assert "`key`" in cp_section
    assert "COLLATE=utf8mb4_0900_bin" in _MYSQL_SCHEMA
    assert "COLLATE=utf8mb4_bin" not in _MYSQL_SCHEMA
    assert "ENGINE=InnoDB" in _MYSQL_SCHEMA
    assert "DROP TRIGGER" not in _MYSQL_SCHEMA
    assert "CREATE TRIGGER trg_invalidate_edge_projections" in _MYSQL_SCHEMA
    assert "CREATE TRIGGER trg_remove_edge_projections" in _MYSQL_SCHEMA
    # Trigger string DECLARE variables must explicitly bind utf8mb4_0900_bin (no 1267 mix in default ai_ci DBs).
    trig_sql = _MYSQL_SCHEMA.split("CREATE TRIGGER trg_invalidate_edge_projections", 1)[1].split("CREATE TRIGGER trg_remove_edge_projections", 1)[0]
    for decl in re.findall(r"DECLARE\s+v_\w+\s+VARCHAR\([^)]+\)[^;]*;", trig_sql):
        assert "COLLATE utf8mb4_0900_bin" in decl, f"Trigger variable missing utf8mb4_0900_bin: {decl}"

    from types import SimpleNamespace

    from fs.sql_adapter.driver import PyMySQLDriver

    assert PyMySQLDriver().is_duplicate_ddl_error(SimpleNamespace(args=(1359, "Trigger already exists"))) is True


def test_mysql_skill_candidate_evidence_uses_virtual_generated_pk_with_fk():
    """InnoDB rejects FK ON DELETE CASCADE on base columns of STORED generated columns."""
    table_sql = _MYSQL_SCHEMA.split("CREATE TABLE IF NOT EXISTS skill_candidate_evidence", 1)[1].split(";", 1)[0]
    assert "GENERATED ALWAYS AS" in table_sql
    assert "VIRTUAL" in table_sql
    assert "STORED" not in table_sql
    assert "UNIQUE KEY uq_skill_candidate_evidence (evidence_pk)" in table_sql
    assert "ON DELETE CASCADE" in table_sql
    # Never use generated columns as PRIMARY KEY (use AUTO_INCREMENT PK + UNIQUE KEY on SHA-256 hash).
    assert "PRIMARY KEY (edge_pk)" not in _MYSQL_SCHEMA
    assert "PRIMARY KEY (example_pk)" not in _MYSQL_SCHEMA
    assert "UNIQUE KEY uq_relation_edges_pk (edge_pk)" in _MYSQL_SCHEMA
    assert "UNIQUE KEY uq_skill_example_evidence_pk (example_pk)" in _MYSQL_SCHEMA


def test_mysql_schema_columns_and_innodb_key_limits():
    """Check shared table columns and the InnoDB key limit across MySQL tables."""
    def _extract_cols(sql: str) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        clean = _strip_sql_comments(sql)
        for m in re.finditer(
            r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?([a-zA-Z_]\w*)`?\s*\((.*?)\)\s*(?:ENGINE[^;]*)?;",
            clean,
            re.IGNORECASE | re.DOTALL,
        ):
            cols = set()
            for line in m.group(2).splitlines():
                s = line.strip()
                if not s:
                    continue
                head = s.split()[0].upper()
                if head in {
                    "PRIMARY", "UNIQUE", "INDEX", "KEY", "CONSTRAINT", "CHECK", "FOREIGN",
                    "GENERATED", "REFERENCES", "SHA2(", "CONCAT(", "OCTET_LENGTH(", ")",
                } or head.startswith(("SHA2(", "CONCAT(", "OCTET_LENGTH(")):
                    continue
                if re.match(r"^`?[a-zA-Z_]\w*`?\s+", s):
                    col = s.split()[0].strip("`")
                    if col.upper() not in {"ON", "FROM", "USING", "STORED,", "VIRTUAL,"}:
                        cols.add(col)
            out[m.group(1)] = cols
        for m in re.finditer(
            r"ALTER\s+TABLE\s+`?([a-zA-Z_]\w*)`?\s+ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?`?([a-zA-Z_]\w*)`?",
            clean,
            re.IGNORECASE,
        ):
            if m.group(1) in out:
                out[m.group(1)].add(m.group(2))
        return out

    pg_cols, my_cols = _extract_cols(_PG_SCHEMA), _extract_cols(_MYSQL_SCHEMA)
    # KEY also starts an index declaration, so check the credential column explicitly.
    for schema in (_PG_SCHEMA, _MYSQL_SCHEMA):
        users = schema.split("CREATE TABLE IF NOT EXISTS cp_users (", 1)[1].split(";", 1)[0]
        assert re.search(r"^\s*`?key`?\s+VARCHAR\(64\)\s+NOT NULL", users, re.M | re.I)
    for table, expected in pg_cols.items():
        if not _requires_mysql_parity(table):
            continue
        missing = expected - my_cols[table]
        assert not missing, f"MySQL table {table} missing columns: {sorted(missing)}"

    # Verify length-prefixed SHA2 generated keys (no NUL-delimiter ambiguity) and <= 3072-byte InnoDB keys.
    assert "CONCAT_WS(CHAR(0)" not in _MYSQL_SCHEMA
    assert _MYSQL_SCHEMA.count("OCTET_LENGTH(") >= 11
    for m in re.finditer(
        r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?([a-zA-Z_]\w*)`?\s*\((.*?)\)\s*ENGINE",
        _strip_sql_comments(_MYSQL_SCHEMA),
        re.IGNORECASE | re.DOTALL,
    ):
        tname, body = m.group(1), m.group(2)
        lens: dict[str, int] = {}
        for line in body.splitlines():
            cm = re.match(r"\s*`?([a-zA-Z_]\w*)`?\s+(VARCHAR|CHAR)\((\d+)\)(.*)", line, re.IGNORECASE)
            if cm:
                bpc = 1 if "ascii" in cm.group(4).lower() else 4
                lens[cm.group(1)] = int(cm.group(3)) * bpc
            elif re.match(r"\s*`?([a-zA-Z_]\w*)`?\s+(BIGINT|INT|DATETIME|DOUBLE|FLOAT)", line, re.IGNORECASE):
                lens[line.strip().split()[0].strip("`")] = 8
        for km in re.finditer(r"(PRIMARY KEY|UNIQUE KEY\s+\w+|INDEX\s+\w+)\s*\(([^)]+)\)", body, re.IGNORECASE):
            total = 0
            for part in km.group(2).split(","):
                pm = re.match(r"\s*`?([a-zA-Z_]\w*)`?(?:\((\d+)\))?", part.strip())
                if pm:
                    total += int(pm.group(2)) * 4 if pm.group(2) else lens.get(pm.group(1), 0)
            assert total <= 3072, f"{tname} {km.group(1)} exceeds InnoDB 3072-byte key limit ({total})"


def test_split_mysql_schema_statements_handles_triggers_and_literals():
    from fs.sql_adapter.schema import split_mysql_schema_statements

    stmts = split_mysql_schema_statements()
    triggers = [s for s in stmts if s.upper().startswith("CREATE TRIGGER")]
    assert "trg_invalidate_edge_projections" in triggers[0] and triggers[0].rstrip().endswith("END")
    assert "trg_remove_edge_projections" in triggers[1] and triggers[1].rstrip().endswith("END")
    assert "trg_remember_workspace_sync_account" in triggers[2]
    assert "trg_remember_outbox_account" in triggers[3]
    storage_tables = {"context_nodes", "relation_edges", "session_archives", "trace_events", "trace_sessions", "trace_session_events"}
    storage_triggers = [s.split()[3:7] for s in triggers if s.startswith("CREATE TRIGGER trg_billing_storage_account_")]
    assert sorted(storage_triggers) == sorted(
        ["AFTER", event, "ON", table] for table in storage_tables for event in ("INSERT", "UPDATE")
    )
    backfill, = [s for s in stmts if s.startswith("INSERT IGNORE INTO billing_storage_accounts")]
    assert all(f"SELECT account_id FROM {table}" in backfill for table in storage_tables)
    assert any("CREATE TABLE IF NOT EXISTS session_archives" in s for s in stmts)
    assert any("CREATE TABLE IF NOT EXISTS skill_work_accounts" in s for s in stmts)

    custom = """
    CREATE TABLE IF NOT EXISTS t_lit (event VARCHAR(32), begin INT DEFAULT 0, note VARCHAR(32) DEFAULT 'a; END;');
    CREATE DEFINER = 'root'@'localhost' TRIGGER trg_demo AFTER UPDATE ON t_lit
    FOR EACH ROW
    BEGIN
        DECLARE x VARCHAR(32) DEFAULT 'inner; END;';
        IF NEW.begin > 0 THEN
            SET @v = CASE WHEN NEW.begin = 1 THEN 'one' ELSE 'many' END;
        END IF;
    END;
    CREATE TABLE IF NOT EXISTS t_after (id INT PRIMARY KEY);
    """
    parts = split_mysql_schema_statements(custom)
    assert len(parts) == 3
    assert parts[0].startswith("CREATE TABLE IF NOT EXISTS t_lit")
    assert parts[1].startswith("CREATE DEFINER = 'root'@'localhost' TRIGGER trg_demo")
    assert parts[2].startswith("CREATE TABLE IF NOT EXISTS t_after")


def test_apply_mysql_schema_recovers_from_partial_initialization():
    import pytest

    from fs.sql_adapter.schema import apply_mysql_schema, split_mysql_schema_statements

    class _MySQLError(Exception):
        pass

    class _PartialMySQLCursor:
        def __init__(self, *, fail_on_stmt_idx: int | None = None):
            self.tables: set[str] = set()
            self.triggers: set[str] = set()
            self.indexes: set[tuple[str, str]] = set()
            self.executed: list[str] = []
            self.fail_on_stmt_idx = fail_on_stmt_idx

        def execute(self, stmt: str) -> None:
            idx = len(self.executed)
            self.executed.append(stmt)
            if self.fail_on_stmt_idx is not None and idx == self.fail_on_stmt_idx:
                raise _MySQLError(2013, "Lost connection during init")
            m_tbl = _CREATE_TABLE_RE.search(stmt)
            if m_tbl:
                self.tables.add(m_tbl.group(1))
                return
            m_idx = re.match(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+`?(\w+)`?\s+ON\s+`?(\w+)`?", stmt, re.IGNORECASE)
            if m_idx:
                key = (m_idx.group(2), m_idx.group(1))
                if key in self.indexes:
                    raise _MySQLError(1061, f"Duplicate key name '{m_idx.group(1)}'")
                self.indexes.add(key)
                return
            m_trg = re.match(r"CREATE\s+TRIGGER\s+`?(\w+)`?", stmt, re.IGNORECASE)
            if m_trg:
                name = m_trg.group(1)
                if name in self.triggers:
                    raise _MySQLError(1359, "Trigger already exists")
                self.triggers.add(name)

    stmts = split_mysql_schema_statements()
    first_trg_idx = next(i for i, s in enumerate(stmts) if "trg_invalidate_edge_projections" in s)
    # Run 1 fails right after creating the first trigger, before the second trigger and session_archives+.
    cur = _PartialMySQLCursor(fail_on_stmt_idx=first_trg_idx + 1)
    with pytest.raises(_MySQLError, match="Lost connection"):
        apply_mysql_schema(cur)
    assert "trg_invalidate_edge_projections" in cur.triggers
    assert "trg_remove_edge_projections" not in cur.triggers
    assert "session_archives" not in cur.tables

    # Run 2 retries from partial state: skips errno 1359 on the first trigger and creates all remaining objects.
    cur.fail_on_stmt_idx = None
    assert apply_mysql_schema(cur) == len(stmts)
    assert cur.triggers == {s.split()[2] for s in stmts if s.startswith("CREATE TRIGGER ")}
    assert "session_archives" in cur.tables
    assert "skill_work_accounts" in cur.tables
    assert "billing_credit_events" in cur.tables
    assert "billing_known_accounts" in cur.tables
    assert cur.tables == set(_CREATE_TABLE_RE.findall(_strip_sql_comments(_MYSQL_SCHEMA)))
    assert {("feedback_log", "idx_feedback_session"), ("feedback_log", "idx_feedback_retrieval"),
            ("feedback_revocations", "idx_feedback_revocations_owner")} <= cur.indexes

    # Run 3 re-runs on a fully initialized database cleanly (including duplicate CREATE INDEX errno 1061).
    assert apply_mysql_schema(cur) == len(stmts)


def test_apply_mysql_schema_only_ignores_1359_on_create_trigger():
    import pytest

    from fs.sql_adapter.schema import apply_mysql_schema

    class _MySQLError(Exception):
        pass

    class _RaisingCursor:
        def __init__(self, exc: Exception):
            self.exc = exc

        def execute(self, stmt: str) -> None:
            raise self.exc

    # Non-trigger statement raising errno 1359 MUST propagate.
    with pytest.raises(_MySQLError):
        apply_mysql_schema(_RaisingCursor(_MySQLError(1359, "Unexpected 1359")), "CREATE TABLE IF NOT EXISTS t1 (id INT);")

    # CREATE TRIGGER raising a non-1359 error MUST propagate.
    trig_sql = "CREATE TRIGGER trg_x BEFORE DELETE ON context_nodes FOR EACH ROW BEGIN DELETE FROM ogmem_xact_locks WHERE lock_key = 0; END;"
    with pytest.raises(_MySQLError):
        apply_mysql_schema(_RaisingCursor(_MySQLError(1419, "SUPER privilege required")), trig_sql)
    with pytest.raises(_MySQLError):
        apply_mysql_schema(_RaisingCursor(_MySQLError(1050, "Table already exists")), trig_sql)

    # Non-index DDL raising errno 1061 MUST propagate, and CREATE INDEX raising non-1061 MUST propagate.
    with pytest.raises(_MySQLError):
        apply_mysql_schema(_RaisingCursor(_MySQLError(1061, "Duplicate key name")), "CREATE TABLE IF NOT EXISTS t1 (id INT);")
    with pytest.raises(_MySQLError):
        apply_mysql_schema(_RaisingCursor(_MySQLError(1072, "Key column does not exist")), "CREATE INDEX idx_t1 ON t1 (missing_col);")
