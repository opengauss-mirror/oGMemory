"""Internal same-database recovery, preserving SQL types with COPY CSV.

Only explicitly owned tables are touched. The caller supplies an administrator
connection and holds instance maintenance. Known projection triggers are suspended
transactionally during restore; constraints and unrelated tables stay intact.
"""
import csv
import hashlib
import os
import tempfile
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from functools import cached_property
from itertools import groupby
from pathlib import Path

from psycopg2 import errors, extensions, sql

from fs.sql_adapter.pool import dialect_from_server_version, sql_transaction_outcome
from fs.sql_adapter.resource_identity import sql_resource_identity
from service.migration.durability import file_digest, sync_directory_and_parent
from service.migration.package import PackageError

# Format 3 only includes rows physically owned by each selected table.
_COPY_FORMAT = 3
_EXPLICIT_SEQUENCE_FORMAT = 4


def _check_trace_parents(cur, events, sessions):
    cur.execute(sql.SQL(
        "SELECT 1 FROM ONLY {} AS event WHERE NOT EXISTS "
        "(SELECT 1 FROM ONLY {} AS parent WHERE parent.uri=event.evidence_uri "
        "AND parent.account_id=event.account_id) LIMIT 1"
    ).format(events, sessions))
    if cur.fetchone() is not None:
        raise PackageError("SQL recovery trace_session_events has events without a same-account parent")


@dataclass(frozen=True)
class _TriggerRule:
    tables: frozenset[str]
    function: str
    dependency: str
    # A replay check identifies a trigger that must remain enabled while restoring.
    replay_check: Callable | None = None


# The same gate also covers tenant purge, which removes account directory rows.
_TRIGGER_RULES = {
    "trg_billing_storage_account": _TriggerRule(
        frozenset({"context_nodes", "relation_edges", "session_archives", "trace_events",
                   "trace_sessions", "trace_session_events"}),
        "ogmem_register_billing_storage_account", "billing_storage_accounts",
    ),
    "remember_workspace_sync_account": _TriggerRule(
        frozenset({"code_workspace_sync_roots"}), "remember_workspace_sync_account", "code_workspace_sync_accounts",
    ),
    "remember_outbox_account": _TriggerRule(
        frozenset({"outbox_events"}), "remember_outbox_account", "outbox_known_accounts",
    ),
    "require_visible_trace_parent": _TriggerRule(
        frozenset({"trace_session_events"}), "require_visible_trace_parent", "trace_sessions", _check_trace_parents,
    ),
}


def _replayed_triggers(layout):
    for table in layout:
        for trigger, enabled in table["triggers"]:
            rule = _TRIGGER_RULES.get(trigger)
            if enabled == "O" and rule and rule.replay_check:
                yield table["table"], trigger, rule


def _columns_by_table(layout):
    return {table["table"]: table["columns"] for table in layout}


@dataclass(frozen=True)
class _SequenceState:
    table: str | None
    column: str | None
    sequence: str
    value: int
    called: bool

    @property
    def identity(self):
        return self.table, self.column, self.sequence


@dataclass(frozen=True)
class _CheckedSQLResources:
    identity: dict
    layout: list[dict]
    order: list[str]
    sequences: list[_SequenceState]


class SQLBackup:
    def __init__(self, connection, schema, tables, *, sequences=(), recovery_write_scope=nullcontext):
        self.conn = connection
        self.schema = schema
        self.tables = tuple(tables)
        self.sequences = tuple(sequences)
        self._recovery_write_scope = recovery_write_scope
        if not tables or len(set(tables)) != len(tables):
            raise ValueError("distinct owned tables are required")

    def _identity(self, *, include_sequences):
        objects = self.tables + self.sequences if include_sequences else self.tables
        return sql_resource_identity(self.conn, [(self.schema, name) for name in objects])

    def _table(self, name):
        return sql.Identifier(self.schema, name)

    def _layout(self):
        result = []
        if "context_nodes" in self.tables and not {"edge_projection_jobs", "relation_edges"}.issubset(self.tables):
            raise PackageError("context recovery must include its trigger-maintained relation tables")
        with self.conn.cursor() as cur:
            for name in self.tables:
                cur.execute("SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relname=%s AND c.relkind='r'", (self.schema, name))
                row = cur.fetchone()
                if not row:
                    raise PackageError("SQL recovery table is missing")
                oid = row[0]
                cur.execute(
                    "SELECT t.tgname,t.tgenabled,p.proname,n.nspname "
                    "FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid "
                    "JOIN pg_namespace n ON n.oid=p.pronamespace "
                    "WHERE t.tgrelid=%s AND NOT t.tgisinternal ORDER BY t.tgname", (oid,),
                )
                triggers = []
                for trigger, enabled, function, namespace in cur.fetchall():
                    self._check_trigger(name, trigger, enabled, function, namespace)
                    triggers.append([trigger, enabled])
                cur.execute("SELECT attname,format_type(atttypid,atttypmod),attnotnull FROM pg_attribute WHERE attrelid=%s AND attnum>0 AND NOT attisdropped ORDER BY attnum", (oid,))
                result.append({"table": name, "oid": oid, "columns": [list(r) for r in cur], "triggers": triggers})
        return result

    def _check_trigger(self, table, trigger, enabled, function, namespace):
        legacy = {"trg_invalidate_edge_projections", "trg_remove_edge_projections",
                  "ogmemory_space_source_revision", "ogmemory_space_source_change", "ogmemory_queue_agfs_cleanup"}
        if table == "context_nodes" and trigger in legacy and enabled in {"O", "D"}:
            if trigger in {"ogmemory_queue_agfs_cleanup", "ogmemory_space_source_change"} and "outbox_events" not in self.tables:
                raise PackageError("context recovery must include its AGFS cleanup queue")
            return
        rule = _TRIGGER_RULES.get(trigger)
        if (rule and table in rule.tables and function == rule.function and namespace == self.schema
                and enabled in {"O", "D"}):
            if rule.dependency not in self.tables:
                raise PackageError(f"SQL recovery for {table}.{trigger} must include {rule.dependency}")
            return
        raise PackageError(f"SQL recovery table has unsupported side-effect triggers: {table}.{trigger}")

    def _checked_layout(self, *, check_replay_rows=False):
        layout = self._layout()
        ordered = self._order(layout)
        with self.conn.cursor() as cur:
            self._require_unfiltered_reads(cur)
            for name in ordered:
                try:
                    cur.execute(sql.SQL("SELECT * FROM ONLY {} LIMIT 0").format(self._table(name)))
                    qualified = self._table(name).as_string(self.conn)
                    cur.execute("SELECT has_table_privilege(%s,'INSERT') AND has_table_privilege(%s,'DELETE')",
                                (qualified, qualified))
                    if not cur.fetchone()[0]:
                        raise PackageError(f"SQL recovery connection lacks write privileges for {name}")
                except errors.InsufficientPrivilege as exc:
                    raise PackageError(f"SQL recovery connection cannot read all rows of {name}; check privileges and RLS") from exc
            if check_replay_rows:
                for name, _, rule in _replayed_triggers(layout):
                    rule.replay_check(cur, self._table(name), self._table(rule.dependency))
        return layout, ordered

    def _checked_resources(self, *, include_sequences, check_replay_rows=False):
        layout, order = self._checked_layout(check_replay_rows=check_replay_rows)
        sequences = []
        with self.conn.cursor() as cur:
            for table, column, sequence in self._owned_sequences(layout, include_sequences=include_sequences):
                try:
                    if self._dialect.name == "postgresql":
                        cur.execute(
                            "SELECT has_sequence_privilege(%s,'SELECT') AND has_sequence_privilege(%s,'UPDATE')",
                            (sequence, sequence),
                        )
                        if not cur.fetchone()[0]:
                            raise PackageError(f"SQL recovery requires SELECT and UPDATE on sequence {sequence}")
                    value, called = self._sequence_state(cur, sequence)
                except (errors.UndefinedTable, errors.InsufficientPrivilege) as exc:
                    raise PackageError(f"SQL recovery cannot read sequence {sequence}") from exc
                sequences.append(_SequenceState(table, column, sequence, value, called))
        return _CheckedSQLResources(
            identity=self._identity(include_sequences=include_sequences), layout=layout,
            order=order, sequences=sequences,
        )

    def check_compatibility(self):
        try:
            self._client_encoding()
            self._checked_resources(include_sequences=True, check_replay_rows=True)
        finally:
            self.conn.rollback()

    @cached_property
    def _dialect(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT version()")
            return dialect_from_server_version(cur.fetchone()[0])

    def _require_unfiltered_reads(self, cur):
        if self._dialect.name == "postgresql":
            # Fail queries that would be filtered without granting extra privileges.
            cur.execute("SET LOCAL row_security = off")
            return
        # openGauss lacks PostgreSQL's row_security setting. Use the same
        # role requirement as the all-account SQL migration adapter.
        query = self._dialect.migration_admin_query
        if query is not None:
            cur.execute(query)
            if cur.fetchone()[0]:
                return
        raise PackageError("SQL recovery requires a database administrator with RLS bypass")

    def _order(self, layout):
        names = {table["oid"]: table["table"] for table in layout}
        dependencies = {name: set() for name in names.values()}
        with self.conn.cursor() as cur:
            cur.execute("SELECT conrelid,confrelid FROM pg_constraint WHERE contype='f'")
            for child, parent in cur:
                if parent in names and child not in names:
                    raise PackageError("SQL backup scope has an external dependent table")
                if child in names and parent in names and child != parent:
                    dependencies[names[child]].add(names[parent])
        for name, _, rule in _replayed_triggers(layout):
            dependencies[name].add(rule.dependency)
        ordered = []
        while dependencies:
            ready = sorted(name for name, parents in dependencies.items() if not parents)
            if not ready:
                raise PackageError("cyclic SQL table dependencies require a dedicated recovery adapter")
            for name in ready:
                ordered.append(name)
                dependencies.pop(name)
            for parents in dependencies.values():
                parents.difference_update(ready)
        return ordered

    def _copy_out(self, name, columns, file):
        # Keep accounts contiguous for COPY under the account's scope.
        order = sql.SQL('t.account_id COLLATE "C", ') if any(
            column[0] == "account_id" for column in columns
        ) else sql.SQL("")
        query = sql.SQL(
            "COPY (SELECT t.* FROM ONLY {} t ORDER BY {}row_to_json(t)::text) TO STDOUT WITH CSV"
        ).format(self._table(name), order)
        with self.conn.cursor() as cur:
            self._set_copy_format(cur)
            self._require_unfiltered_reads(cur)
            try:
                cur.copy_expert(query.as_string(self.conn), file)
            except errors.InsufficientPrivilege as exc:
                raise PackageError(f"SQL recovery connection cannot read all rows of {name}; check privileges and RLS") from exc

    @staticmethod
    def _set_copy_format(cur):
        # ISO outputs a numeric timezone offset. Legacy float output can round values.
        cur.execute("SET LOCAL DateStyle TO 'ISO, YMD'")
        cur.execute("SET LOCAL TimeZone TO 'UTC'")
        cur.execute("SET LOCAL extra_float_digits = 3")
        cur.execute("SET LOCAL bytea_output = 'hex'")

    def _client_encoding(self):
        if self.conn.autocommit:
            raise PackageError("SQL recovery requires a transactional connection")
        with self.conn.cursor() as cur:
            cur.execute("SHOW client_encoding")
            encoding = cur.fetchone()[0]
        codec = extensions.encodings.get(encoding)
        if codec is None or codec != extensions.encodings.get(self.conn.encoding):
            raise PackageError("SQL client encoding differs from the connection driver")
        return encoding

    def _owned_sequences(self, layout, *, include_sequences):
        if include_sequences:
            for name in self.sequences:
                yield None, None, self._table(name).as_string(self.conn)
        with self.conn.cursor() as cur:
            for table in layout:
                name = table["table"]
                qualified = self._table(name).as_string(self.conn)
                for column, _, _ in table["columns"]:
                    cur.execute("SELECT pg_get_serial_sequence(%s,%s)", (qualified, column))
                    sequence = cur.fetchone()[0]
                    if sequence:
                        yield name, column, sequence

    @staticmethod
    def _sequence_state(cur, sequence):
        cur.execute(
            "SELECT n.nspname,c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE c.oid=%s::regclass", (sequence,),
        )
        namespace, name = cur.fetchone()
        cur.execute(sql.SQL("SELECT last_value,is_called FROM {}").format(sql.Identifier(namespace, name)))
        return tuple(cur.fetchone())

    def capture(self, destination):
        destination = Path(destination)
        destination.mkdir(mode=0o700)
        files = {}
        try:
            encoding = self._client_encoding()
            resources = self._checked_resources(include_sequences=True, check_replay_rows=True)
            columns = _columns_by_table(resources.layout)
            for number, name in enumerate(resources.order):
                filename = f"table-{number}.csv"
                with (destination / filename).open("xb") as stream:
                    self._copy_out(name, columns[name], stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                files[name] = {"file": filename, "sha256": file_digest(destination / filename)}
            self.conn.rollback()  # Capture is read-only; do not retain a transaction.
        except BaseException:
            self.conn.rollback()
            raise
        sync_directory_and_parent(destination)
        manifest = {"resource": resources.identity, "schema": self.schema, "layout": resources.layout,
                    "order": resources.order, "files": files, "sequences": [asdict(entry) for entry in resources.sequences],
                    "copy_format": _EXPLICIT_SEQUENCE_FORMAT if self.sequences else _COPY_FORMAT, "client_encoding": encoding}
        self.verify_live(destination, manifest)
        return manifest

    def validate(self, destination, manifest):
        try:
            self._validate(destination, manifest)
        finally:
            self.conn.rollback()

    def _validate(self, destination, manifest):
        # Older recovery points captured table-owned sequences only. Their lexical
        # generation sequence remains monotonic when restoring those points.
        include_sequences = manifest.get("copy_format") == _EXPLICIT_SEQUENCE_FORMAT
        if (include_sequences and not self.sequences) or (not include_sequences and manifest.get("copy_format") != _COPY_FORMAT):
            raise PackageError("unsupported SQL backup COPY format")
        if self._client_encoding() != manifest.get("client_encoding"):
            raise PackageError("SQL client encoding differs from backup")
        resources = self._checked_resources(include_sequences=include_sequences)
        if (resources.identity != manifest["resource"] or manifest["schema"] != self.schema
                or resources.layout != manifest["layout"]):
            raise PackageError("SQL recovery target or table layout differs from backup")
        if resources.order != manifest["order"] or set(manifest["files"]) != set(self.tables):
            raise PackageError("SQL recovery table scope differs from backup")
        for number, name in enumerate(manifest["order"]):
            entry = manifest["files"][name]
            if entry["file"] != f"table-{number}.csv" or file_digest(Path(destination) / entry["file"]) != entry["sha256"]:
                raise PackageError("SQL backup checksum mismatch")
        expected = {entry.identity for entry in resources.sequences}
        found = set()
        for entry in manifest["sequences"]:
            key = (entry["table"], entry["column"], entry["sequence"])
            if key in found or type(entry["value"]) is not int or type(entry["called"]) is not bool:
                raise PackageError("invalid SQL sequence state in backup")
            found.add(key)
        if found != expected:
            raise PackageError("SQL sequence scope differs from backup")

    def _copy_in(self, cur, name, path, columns):
        command = sql.SQL("COPY {} FROM STDIN WITH CSV").format(self._table(name))
        names = [column[0] for column in columns]
        if 'account_id' not in names:
            with path.open('rb') as stream:
                cur.copy_expert(command.as_string(self.conn), stream)
            return
        # openGauss enforces account CHECK constraints even for SYSADMIN.
        # COPY must use the stored account, including during rollback. Preserve
        # CSV values exactly; a quoted empty string differs from SQL NULL.
        account_index = names.index('account_id')
        cur.execute("SELECT set_config('app.scope_mode','system_worker',true)")
        csv.field_size_limit(2**31 - 1)
        encoding = extensions.encodings[self.conn.encoding]
        with path.open('r', encoding=encoding, newline='') as source:
            def rows():
                lines = []
                def capture_lines():
                    for line in source:
                        lines.append(line)
                        yield line
                for row in csv.reader(capture_lines()):
                    yield row[account_index], ''.join(lines)
                    lines.clear()
            for account, group in groupby(rows(), key=lambda row: row[0]):
                cur.execute("SELECT set_config('app.account_id',%s,true)", (account,))
                with tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode='w+', encoding=encoding, newline='') as stream:
                    for _, raw in group:
                        stream.write(raw)
                    stream.seek(0)
                    cur.copy_expert(command.as_string(self.conn), stream)

    def restore(self, destination, manifest):
        self.validate(destination, manifest)
        return self._restore_prevalidated(destination, manifest)

    def _restore_prevalidated(self, destination, manifest):
        with self._recovery_write_scope(), sql_transaction_outcome(self.conn):
            columns = _columns_by_table(manifest["layout"])
            replayed = {(name, trigger) for name, trigger, _ in _replayed_triggers(manifest["layout"])}
            triggers = [
                (self._table(table["table"]), sql.Identifier(trigger))
                for table in manifest["layout"]
                for trigger, enabled in table["triggers"]
                if enabled == "O" and (table["table"], trigger) not in replayed
            ]
            with self.conn.cursor() as cur:
                self._set_copy_format(cur)
                self._require_unfiltered_reads(cur)
                # Replay stored rows exactly: source epochs must not regenerate,
                # and deleting imported nodes must not enqueue new GC work.
                for table, trigger in triggers:
                    cur.execute(sql.SQL('ALTER TABLE {} DISABLE TRIGGER {}').format(table, trigger))
                for name in reversed(manifest["order"]):
                    cur.execute(sql.SQL("DELETE FROM ONLY {}").format(self._table(name)))
                for name in manifest["order"]:
                    self._copy_in(cur, name, Path(destination) / manifest['files'][name]['file'], columns[name])
                for entry in manifest["sequences"]:
                    cur.execute("SELECT setval(%s::regclass,%s,%s)", (entry["sequence"], entry["value"], entry["called"]))
                for table, trigger in triggers:
                    cur.execute(sql.SQL('ALTER TABLE {} ENABLE TRIGGER {}').format(table, trigger))
        self._verify_live(manifest)

    def verify_live(self, destination, manifest):
        self.validate(destination, manifest)
        self._verify_live(manifest)

    def _verify_live(self, manifest):
        try:
            columns = _columns_by_table(manifest["layout"])
            for name in manifest["order"]:
                with tempfile.TemporaryFile() as stream:
                    self._copy_out(name, columns[name], stream)
                    stream.seek(0)
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    if digest != manifest["files"][name]["sha256"]:
                        raise PackageError("restored SQL data differs from backup")
            with self.conn.cursor() as cur:
                for entry in manifest["sequences"]:
                    if self._sequence_state(cur, entry["sequence"]) != (entry["value"], entry["called"]):
                        raise PackageError("restored SQL sequence differs from backup")
        finally:
            self.conn.rollback()
