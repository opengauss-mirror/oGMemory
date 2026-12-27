"""Strict offline canonical storage adapters. Never run extraction or workers."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext
from itertools import groupby
from typing import Protocol

from core.agfs_layout import LEXICAL_OUTBOX_DIR, SHARED_CONTENT_DIRECTORY
from fs.sql_adapter.pool import sql_transaction_outcome
from service.migration.package import PackageError
from service.migration.records import (
    ARCHIVE_FIELDS,
    EDGE_FIELDS,
    MIRRORS,
    NODE_FIELDS,
    RUNTIME_META,
    archive_to_node,
    identity,
    node_to_archive,
    normalize_archive,
    normalize_node,
    runtime_node,
    write_operation_path,
)
from service.migration.resources import FEEDBACK_TABLES


class MigrationStorage(Protocol):
    """Canonical content contract; adapters own layout, permissions and types."""

    backend: str

    def check(self, *, empty: bool = False) -> None: ...
    def description(self) -> dict: ...
    def validate_restore(self, inv, existing=None, *, physically_checked_inventories=()) -> None:
        """Validate the complete logical layout before writes.

        AGFS may skip directory probes only for paths physically inspected on the
        same target during this uninterrupted maintenance window. Inventories
        from a package, a previous preflight or another target alone are not proof.
        """
    def export_records(self, kinds: tuple[str, ...]) -> Iterator[tuple[str, dict]]: ...
    def records(self, kind: str) -> Iterator[dict]: ...
    def restore(self, kind: str, records: Iterable[dict]) -> None: ...
    def close(self) -> None: ...


def _stored_edge(edge):
    record = {key: edge[key] for key in EDGE_FIELDS}
    if edge.get("target_created_at") is not None:
        record["target_created_at"] = edge["target_created_at"]
    return record


def _check_session_state(content, uri):
    from service.extraction_recovery_discovery import recovery_discovery_hint

    try:
        hint = recovery_discovery_hint(json.loads(content))
    except (ValueError, TypeError, AttributeError) as exc:
        raise PackageError('cannot inspect session state for unfinished extraction') from exc
    status = (hint.get('task') or {}).get('status')
    unfinished = {'queued', 'running', 'failed', 'needs_confirmation'}
    if not isinstance(status, str) or status not in unfinished:
        if hint.get('agent_turn_pending'):
            status = 'agent_turn_pending'
        elif isinstance(status, (list, dict)):
            raise PackageError('cannot inspect session state for unfinished extraction')
        else:
            return
    actions = {
        'agent_turn_pending': '等待 Agent 记忆提取完成',
        'failed': '检查提取任务的失败原因并重试',
        'needs_confirmation': '确认并处理待确认的提取任务',
    }
    account, parts = identity(uri)
    action = actions.get(status, '等待后台提取完成')
    raise PackageError(
        f'会话提取未完成（unfinished session extraction）。账户 {json.dumps(account, ensure_ascii=False)}，'
        f'会话 {json.dumps(parts[1] if len(parts) > 1 else uri, ensure_ascii=False)}，状态 {status}。请{action}后重新导出。'
    )


class SQLStorage:
    backend = "sql"
    snapshot_events = ('UPSERT_CONTEXT', 'PROJECT_GRAPH')

    def __init__(self, cfg):
        import psycopg2

        if not cfg.sql_connection_string:
            raise PackageError("storage.connection_string is required")
        self.cfg = cfg
        from service.migration.snapshot import source_snapshot_deadline
        from service.migration.sql_snapshot import SnapshotConnection

        deadline = source_snapshot_deadline.get()
        self._snapshot = deadline is not None
        self.conn = (SnapshotConnection(cfg.sql_connection_string, deadline) if self._snapshot
                     else psycopg2.connect(cfg.sql_connection_string))
        from fs.sql_adapter.pool import dialect_from_server_version, resolve_connection_dialect
        from fs.sql_adapter.schema import ensure_schema

        try:
            if self._snapshot and (cfg.sql_dialect or "auto") == "auto":
                with self.conn.cursor() as cur:
                    cur.execute('SELECT version()')
                    self.dialect = dialect_from_server_version(cur.fetchone()[0])
            else:
                self.dialect = resolve_connection_dialect(cfg.sql_dialect or "auto", cfg.sql_connection_string, 10)
            # Both roles bypass forced tenant RLS on their respective engines.
            if self.dialect.migration_admin_query is None:
                raise PackageError("SQL dialect does not support instance migration")
            with self.conn.cursor() as cur:
                cur.execute(self.dialect.migration_admin_query)
                if not cur.fetchone()[0]:
                    raise PackageError(
                        "all-account SQL migration requires a database administrator with RLS bypass"
                    )
                self._empty_text_columns = self.dialect.migration_empty_text_columns(cur)
            if not self._snapshot:
                # End the read-only privilege probe so concurrent initializers
                # can use the idle-connection schema lock and retry path.
                self.conn.rollback()
                ensure_schema(self.conn, self.dialect)
        except Exception:
            self.conn.close()
            raise

    def validate_restore(self, inv, existing=None, *, physically_checked_inventories=()):
        from core.sql_payload import validate_sql_strings

        for kind in ("nodes", "archives", "relations"):
            for record in inv.records(kind):
                if kind == "relations" and "target_created_at" in record:
                    raise PackageError("SQL relation storage cannot preserve a bound target incarnation")
                try:
                    validate_sql_strings(record)
                except ValueError as exc:
                    raise PackageError(f"{exc} in {kind}") from exc

    def description(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT version()")
            version = re.search(
                r"(?:openGauss(?:-lite)?|PostgreSQL)\s+([0-9][0-9A-Za-z.+_-]*)",
                cur.fetchone()[0],
                re.I,
            )
        return {
            "backend": self.backend,
            "database_type": self.dialect.name,
            "database_version": version[1] if version else None,
        }

    def close(self):
        self.conn.close()

    def _finish_read(self):
        # The online read-only transaction belongs to the entire export. An
        # offline adapter ends its read before a later write on the same session.
        if not self._snapshot:
            self.conn.commit()

    def _rows(self, table, columns, where=""):
        # Identifiers and predicates are internal constants, never request input.
        empty_text = set(columns).intersection(self._empty_text_columns.get(table, ()))
        with self.conn.cursor(name="migration_" + table) as cur:
            cur.itersize = 256
            cur.execute(f"SELECT {','.join(columns)} FROM {table} {where}")
            for row in cur:
                record = dict(zip(columns, row, strict=True))
                for column in empty_text:
                    if record[column] is None:
                        record[column] = ""
                yield record

    def check(self, *, empty=False):
        if empty and self.cfg.scene_enabled:
            raise PackageError("scene extensions are not supported by migration v1")
        with self.conn.cursor() as cur:
            cur.execute("SELECT tablename FROM pg_tables WHERE schemaname=current_schema()")
            tables = {r[0] for r in cur}
            unsupported = {
                *FEEDBACK_TABLES,
                "graph_nodes",
                "graph_edges",
                "scene_scopes",
                "scene_snapshot_history",
                "skill_candidates",
                "skill_candidate_evidence",
                "skill_example_evidence",
                "tool_result_artifacts", "spaces", "space_items", "space_jobs",
            }
            for table in sorted((tables & unsupported) - getattr(self, 'supported_extra_tables', frozenset())):
                cur.execute(f"SELECT 1 FROM {table} LIMIT 1")
                if cur.fetchone():
                    raise PackageError(f"unsupported business data: {table}")
            cur.execute(
                "SELECT 1 FROM outbox_events WHERE status IN ('PENDING','PROCESSING','FAILED','DLQ') "
                "AND event_type NOT IN %s LIMIT 1", (self.snapshot_events,)
            )
            if cur.fetchone():
                raise PackageError("unfinished business operations; finish them before migration")
            if empty:
                for table in (
                    "context_nodes",
                    "relation_edges",
                    "session_archives",
                    "outbox_events",
                    "edge_projection_jobs",
                ):
                    cur.execute(f"SELECT 1 FROM {table} LIMIT 1")
                    if cur.fetchone():
                        raise PackageError("target storage is not empty")
        self._finish_read()

    def export_records(self, kinds):
        for kind in kinds:
            for record in self.records(kind):
                yield kind, record

    def _ordinary_node_rows(self):
        return self._rows("context_nodes", NODE_FIELDS)

    def records(self, kind):
        if kind == "nodes":
            for r in self._ordinary_node_rows():
                if runtime_node(r):
                    parts = identity(r['uri'])[1]
                    if (getattr(self, 'content_snapshot', False) and len(parts) == 3
                            and parts[0] == 'sessions' and parts[2] in {'state', 'state.json'}):
                        _check_session_state(r['content'], r['uri'])
                    continue
                if identity(r["uri"])[1][0] == "sessions":
                    raise PackageError(
                        "SQL archive stored in context_nodes; reconcile duplicate layouts first"
                    )
                yield normalize_node(r)
        elif kind == "archives":
            for r in self._rows("session_archives", ARCHIVE_FIELDS):
                yield normalize_archive(r)
        elif kind == "relations":
            yield from self._rows("relation_edges", EDGE_FIELDS)
            # Match SQLRelationStore: use embedded edges only when this source
            # has no authoritative rows, rather than merging stale copies.
            for row in self._rows(
                "context_nodes",
                ("uri", "relations"),
                "WHERE NOT EXISTS (SELECT 1 FROM relation_edges re "
                "WHERE re.from_uri=context_nodes.uri AND re.account_id=context_nodes.account_id)",
            ):
                for edge in row["relations"]:
                    if edge["from_uri"] != row["uri"]:
                        raise PackageError("embedded relation source differs from node")
                    yield _stored_edge(edge)
        else:
            raise PackageError(f"unsupported SQL dataset: {kind}")
        self._finish_read()

    def node_transaction(self):
        """Yield a batch-commit callback, or None for one atomic write."""
        return sql_transaction_outcome(self.conn)

    @staticmethod
    def _bind_write_account(cur, account_id):
        cur.execute(
            "SELECT set_config('app.account_id', %s, true), "
            "set_config('app.scope_mode', 'system_worker', true), "
            "set_config('app.owner_spaces', '{}', true)",
            (account_id,),
        )

    def merge_nodes(self, records):
        """Apply planned changes under exclusive maintenance; preserve runtime metadata."""
        from psycopg2.extras import Json

        with self.node_transaction() as commit_batch:
            columns = [key for key in NODE_FIELDS if key not in {'uri', 'account_id'}]
            for record in records:
                with self.conn.cursor() as cur:
                    self._bind_write_account(cur, record['account_id'])
                    assignments = ','.join(
                        'metadata=metadata || %s::jsonb' if key == 'metadata' else f'{key}=%s'
                        for key in columns)
                    values = [Json(record[key]) if key == 'metadata' else record[key] for key in columns]
                    cur.execute(f'UPDATE context_nodes SET {assignments} WHERE uri=%s AND account_id=%s',
                                [*values, record['uri'], record['account_id']])
                    updated = cur.rowcount
                if not updated:
                    self._restore('nodes', [record], commit_batch=commit_batch)
                    if commit_batch is not None:
                        commit_batch()

    def replace_relations(self, records):
        # The merge plan is the union of existing and imported edges. Existing
        # physical rows also own projections and must survive the mirror update.
        with sql_transaction_outcome(self.conn) as commit:
            self._restore("relations", records, commit_batch=commit, preserve_existing_edges=True)

    def restore(self, kind, records, *, preserve_existing_edges=False):
        with sql_transaction_outcome(self.conn) as commit:
            self._restore(kind, records, commit_batch=commit, preserve_existing_edges=preserve_existing_edges)

    def _restore(self, kind, records, *, commit_batch, preserve_existing_edges=False):
        from psycopg2.extras import Json

        columns = {"nodes": NODE_FIELDS, "archives": ARCHIVE_FIELDS, "relations": EDGE_FIELDS}[kind]
        table = {
            "nodes": "context_nodes",
            "archives": "session_archives",
            "relations": "relation_edges",
        }[kind]
        if kind == "relations":
            columns = (*columns, "account_id")
        # Inventory orders relations by source URI; build each mirror only once.
        groups = (
            groupby(records, key=lambda r: r["from_uri"])
            if kind == "relations" else ((None, records),)
        )
        n = 0
        with self.conn.cursor() as cur:
            for source, group in groups:
                edges = []
                for record in group:
                    r = dict(record)
                    if kind == "relations":
                        r["account_id"] = identity(r["from_uri"])[0]
                        edges.append(record)
                    self._bind_write_account(cur, r["account_id"])
                    values = [Json(r[k]) if k in {"metadata", "messages"} else r[k] for k in columns]
                    parameters = ','.join(['%s'] * len(columns))
                    insert = f"INSERT INTO {table} ({','.join(columns)})"
                    if preserve_existing_edges:
                        cur.execute(
                            f"{insert} SELECT {parameters} WHERE NOT EXISTS (SELECT 1 FROM relation_edges "
                            "WHERE account_id=%s AND from_uri=%s AND to_uri=%s AND relation_type=%s)",
                            [*values, r["account_id"], source, r["to_uri"], r["relation_type"]],
                        )
                    else:
                        cur.execute(f"{insert} VALUES ({parameters})", values)
                    n += 1
                    if commit_batch is not None and n % 256 == 0:
                        commit_batch()
                if kind == "relations":
                    # The final insert may have committed and reset the tenant setting.
                    account = identity(source)[0]
                    self._bind_write_account(cur, account)
                    cur.execute(
                        "UPDATE context_nodes SET relations=%s::jsonb WHERE uri=%s AND account_id=%s",
                        (Json(edges), source, account),
                    )


class AGFSStorage:
    backend = "agfs"
    FILES = {"content.md", ".abstract.md", ".overview.md", ".meta.json", ".relations.json"}
    RUNTIME_DIRS = {".outbox-done", LEXICAL_OUTBOX_DIR, "_system", ".trace"}

    def __init__(self, cfg, client=None, *, write_scope=None):
        from fs.agfs_adapter.client import create_agfs_client

        self.cfg = cfg
        from pyagfs import AGFSClient
        from pyagfs.client import AGFSClient as HTTPClient

        self._owns_client = client is None
        from service.migration.snapshot import source_snapshot_reader_path
        reader_path = source_snapshot_reader_path.get()
        if client is None and reader_path is not None:
            from service.migration.agfs_snapshot import AGFSSnapshotReader

            client = AGFSSnapshotReader(cfg, reader_path)
        self.client = client if client is not None else create_agfs_client(cfg, http_client_class=AGFSClient)
        self.prefix = cfg.agfs_mount_prefix.rstrip("/")
        self._write_scope = write_scope or nullcontext
        self._write_options = {"max_retries": 0} if write_scope and isinstance(self.client, HTTPClient) else {}

    def description(self):
        return {"backend": self.backend, "database_type": None, "database_version": None}

    def close(self):
        if self._owns_client:
            close = getattr(self.client, 'close', None)
            if callable(close):
                close()
            self._owns_client = False

    def _call(self, name, *args, **kwargs):
        from core.operation_deadline import check_deadline, remaining_seconds
        remaining = remaining_seconds()
        from service.migration.agfs_snapshot import AGFSSnapshotReader
        if isinstance(self.client, AGFSSnapshotReader):
            result = self.client.call(name, *args, **kwargs)
            check_deadline()
            return result
        timeout = getattr(self.client, 'timeout', None)
        if remaining is not None and timeout is not None:
            self.client.timeout = min(timeout, remaining)
        try:
            result = getattr(self.client, name)(*args, **kwargs)
            check_deadline()
            return result
        finally:
            if timeout is not None:
                self.client.timeout = timeout

    def _read(self, path):
        from core.operation_deadline import remaining_seconds
        if remaining_seconds() is None:
            return self._call('read', path)
        chunks, offset = [], 0
        while True:
            chunk = self._call('read', path, offset=offset, size=1024 * 1024)
            if not chunk:
                return b''.join(chunks)
            chunks.append(chunk)
            offset += len(chunk)

    def _ls(self, path):
        try:
            entries = self._call('ls', path)
            from core.operation_deadline import check_deadline
            from service.migration.tree_backup import entry_directory
            for entry in entries:
                check_deadline()
                entry_directory(entry)
            return entries
        except Exception as exc:
            from fs.agfs_adapter.client import is_agfs_path_missing

            if is_agfs_path_missing(exc):
                return []
            raise

    def _walk(self, path, *, include_runtime=False, catalog_managed=False):
        entries = self._ls(path)
        lock_named_nodes = set()
        if getattr(self, 'content_snapshot', False) and not include_runtime:
            from fs.agfs_adapter.agfs_context_fs import is_resource_lock_name

            visible = []
            for entry in entries:
                name = entry['name']
                if entry.get('isDir') and isinstance(name, str) and '/' not in name and '\\' not in name and is_resource_lock_name(name):
                    child = path + '/' + name
                    names = {item['name'] for item in self._ls(child)}
                    if not names or ('.meta.json' not in names and self._is_coordination_directory(child, names)):
                        continue
                    lock_named_nodes.add(name)
                visible.append(entry)
            entries = visible
        names = {e["name"] for e in entries}
        if any(not isinstance(n, str) or n in {".", ".."} or "/" in n or "\\" in n for n in names):
            raise PackageError("invalid AGFS directory entry")
        if ".delete_tombstone.json" in names or any(
            n.startswith(".") and (n.endswith("-lock") or n.endswith(".tmp")) for n in names - lock_named_nodes
        ):
            raise PackageError("unfinished AGFS mutation; recover before export")
        if ".meta.json" in names:
            raw = json.loads(self._read(path + "/.meta.json"))
            if raw.get("category") == "state" and identity(raw.get("uri", ""))[1][0] == "sessions":
                if getattr(self, 'content_snapshot', False):
                    _check_session_state(self._read(path + '/content.md'), raw['uri'])
                if include_runtime:
                    yield path, raw
                return  # Runtime session windows are intentionally excluded from exports.
        files = {e["name"] for e in entries if not e.get("isDir")}
        if any(name.startswith(".") and name.endswith(".dreaming-aliases.json") for name in files):
            raise PackageError("migration does not support AGFS Dreaming historical alias files")
        if ".meta.json" in names:
            unknown = files - self.FILES
            if unknown:
                raise PackageError(f"unsupported AGFS payload files: {sorted(unknown)}")
            yield path, raw
        elif files:
            raise PackageError("unrecognized AGFS business files")
        for e in sorted(entries, key=lambda x: x["name"]):
            if e.get("isDir"):
                name = e["name"]
                relative = (path + "/" + name).removeprefix(self.prefix + "/accounts/")
                if write_operation_path(relative.split("/")[1:]):
                    if include_runtime:
                        yield from self._walk(path + "/" + name, include_runtime=True)
                    continue
                parts = relative.split("/")
                if len(parts) == 2 and (name in self.RUNTIME_DIRS or
                                        (catalog_managed and name == SHARED_CONTENT_DIRECTORY)):
                    continue
                if len(parts) == 4 and parts[1] == "sessions" and name == "stage_results":
                    if include_runtime:
                        yield from self._walk(path + "/" + name, include_runtime=True)
                    continue
                if name == ".outbox" and (len(parts) == 2 or ".meta.json" in names
                                         or getattr(self, 'content_snapshot', False)):
                    self._check_outbox(path + "/" + name)
                    continue
                if name.startswith(".") and name not in lock_named_nodes:
                    raise PackageError("unrecognized AGFS state directory")
                yield from self._walk(path + "/" + name, include_runtime=include_runtime,
                                      catalog_managed=catalog_managed)

    def _is_coordination_directory(self, path, names):
        from fs.agfs_adapter.agfs_context_fs import (
            RESOURCE_LOCK_KIND, RESOURCE_LOCK_MARKER, resource_lock_temporary_marker,
            resource_mutation_lock_path, uri_to_path,
        )

        for _ in range(2):
            marker_name = RESOURCE_LOCK_MARKER
            if marker_name not in names:
                # A candidate directory is named for its owner, even before
                # its temporary marker has been renamed into place.
                candidate_token = path.rsplit('-', 1)[-1]
                if not re.fullmatch('[0-9a-f]{32}', candidate_token):
                    return False
                marker_name = resource_lock_temporary_marker(candidate_token)
                if names != {marker_name}:
                    return False
            try:
                marker = json.loads(self._read(path + '/' + marker_name))
                break
            except Exception as exc:
                transient = self._missing(exc) or (
                    marker_name != RESOURCE_LOCK_MARKER and isinstance(exc, ValueError)
                )
                if not transient:
                    raise
                names = {entry['name'] for entry in self._ls(path)}
                if not names:
                    return True
                if '.meta.json' in names:
                    return False
        else:
            return False
        if not isinstance(marker, dict) or marker.get('kind') != RESOURCE_LOCK_KIND:
            return False
        token, uri = marker.get('owner_token'), marker.get('uri')
        if not isinstance(token, str) or re.fullmatch('[0-9a-f]{32}', token) is None or not isinstance(uri, str):
            return False
        expected = resource_mutation_lock_path(self.prefix + uri_to_path(uri))
        if marker_name != RESOURCE_LOCK_MARKER:
            return token == candidate_token and path == f'{expected}-{token}'
        return path in {expected, f'{expected}-{token}'}

    def _check_outbox(self, path):
        from service.migration.tree_backup import _entry_name

        online = getattr(self, 'content_snapshot', False)
        # A publisher can rename a temporary entry, and a worker can finish an
        # event between list and read. Rescan to catch its replacement or DLQ.
        for _ in range(2 if online else 1):
            changed = False
            for entry in self._ls(path):
                if entry.get('isDir'):
                    raise PackageError('outbox contains recovery/dead-letter state')
                name = _entry_name(entry)
                if online and name.endswith('.processing'):
                    continue
                try:
                    event = json.loads(self._read(path + '/' + name))
                except Exception as exc:
                    if not online or not self._missing(exc):
                        raise
                    changed = True
                    continue
                if event.get('event_type') not in {'UPSERT_CONTEXT', 'PROJECT_GRAPH'}:
                    raise PackageError('unfinished business operation in AGFS outbox')
            if not changed:
                break

    @staticmethod
    def _missing(exc):
        from fs.agfs_adapter.client import rejection_status

        return isinstance(exc, FileNotFoundError) or rejection_status(exc) == 404

    def _check_skill_data(self):
        root = self.prefix + "/.ogmemory/trace-store/accounts"
        for entry in self._ls(root):
            name = entry["name"]
            if not entry.get("isDir") or name in {".", ".."} or "/" in name or "\\" in name:
                raise PackageError("unrecognized AGFS trace state")
            account = root + "/" + name
            for collection in ("candidates", "example_evidence"):
                if self._ls(account + "/" + collection):
                    raise PackageError(f"unsupported AGFS business data: {collection}")
            # Legacy stores embed collections in state.json; a backup can be
            # the recoverable state when the main file is absent.
            for item in self._ls(account):
                if item["name"] in {"state.json", "state.json.bak"}:
                    state = json.loads(self._read(account + "/" + item["name"]))
                    if state.get("candidates") or state.get("example_evidence"):
                        raise PackageError("unsupported AGFS skill candidate/evidence data")

    def check(self, *, empty=False):
        if empty and self.cfg.scene_enabled:
            raise PackageError("scene extensions are not supported by migration v1")
        # A nonexistent source prefix is a configuration error, not an empty export.
        if not empty:
            self._call('ls', self.prefix or '/')
        self.check_account_data(empty=empty)

    def check_account_data(self, *, empty=False, catalog_managed=False):
        self._check_skill_data()
        # Consume the scan before publishing a package or writing a target.
        for _ in self._walk(self.prefix + "/accounts", include_runtime=empty, catalog_managed=catalog_managed):
            if empty:
                raise PackageError("target storage is not empty")

    def validate_restore(self, inv, existing=None, *, physically_checked_inventories=()):
        inventories = (inv,) if existing is None else (inv, existing)
        for inventory in inventories:
            for path, kind, key in inventory.storage_paths():
                if inventory is inv and existing is not None:
                    owner = existing.storage_identity(path)
                    if owner is not None and owner != (kind, key):
                        raise PackageError(f"来源记录与目标记录身份不同，但映射到同一 AGFS 路径：{path}")
                if any(len(part.encode("utf-8")) > 255 for part in (self.prefix + path).split("/")):
                    raise PackageError(f"目标 AGFS 路径分段超过 255 个 UTF-8 字节，请检查迁移路径：{self.prefix}{path}")
                parts = path.strip("/").split("/")
                for index, part in enumerate(parts):
                    if part.startswith("."):
                        raise PackageError(f"迁移路径使用了 AGFS 保留目录，请检查来源记录：{path}")
                    if part in self.FILES:
                        parent = "/" + "/".join(parts[:index]) + "/"
                        if any(item.storage_identity(parent) for item in inventories):
                            raise PackageError(f"AGFS 节点文件与目录冲突，请核对来源和目标记录：{path}")

        self._check_payload_directories(inv, physically_checked_inventories)

    def _check_payload_directories(self, inv, physically_checked_inventories):
        # Structural directories (including empty ones) have no inventory row.
        for path, _, _ in inv.storage_paths():
            if any(previous.storage_identity(path) is not None for previous in physically_checked_inventories):
                continue
            for entry in self._ls(self.prefix + path):
                if entry.get("isDir") and entry["name"] in self.FILES:
                    raise PackageError(f"目标 AGFS 已有目录占用了节点文件路径：{path}{entry['name']}")

    def _node(self, path, meta):
        account, _ = identity(meta["uri"])
        from fs.agfs_adapter.agfs_context_fs import uri_to_path

        if path.rstrip("/") != (self.prefix + uri_to_path(meta["uri"])).rstrip("/"):
            raise PackageError("AGFS node URI does not match its physical location")
        r = {
            k: meta.get(k)
            for k in NODE_FIELDS
            if k not in {"metadata", "content", "abstract", "overview"}
        }
        r["account_id"] = account
        r["metadata"] = {k: v for k, v in meta.items() if k not in MIRRORS | RUNTIME_META}
        for field, file in [
            ("content", "content.md"),
            ("abstract", ".abstract.md"),
            ("overview", ".overview.md"),
        ]:
            r[field] = self._read(path + "/" + file).decode("utf-8")
        return r

    def records(self, kind):
        for _, record in self.export_records((kind,)):
            yield record

    def export_records(self, kinds):
        from fs.agfs_adapter.agfs_context_fs import uri_to_path

        if not set(kinds) <= {"nodes", "archives", "relations"}:
            raise PackageError(f"unsupported AGFS datasets: {kinds}")
        for path, meta in self._walk(self.prefix + "/accounts"):
            archive = identity(meta["uri"])[1][0] == "sessions" and meta["category"] == "history"
            kind = "archives" if archive else "nodes"
            if kind in kinds:
                node = self._node(path, meta)
                yield kind, node_to_archive(node) if archive else normalize_node(node)
            if "relations" in kinds and ".relations.json" in {e["name"] for e in self._ls(path)}:
                edges = json.loads(self._read(path + "/.relations.json"))
                if not isinstance(edges, list):
                    raise PackageError("invalid relations file")
                for edge in edges:
                    identity(edge["from_uri"])
                    source_path = self.prefix + uri_to_path(edge["from_uri"])
                    if source_path.rstrip("/") != path.rstrip("/"):
                        raise PackageError("relation source differs from owning node")
                    yield "relations", _stored_edge(edge)

    def _write(self, path, data):
        with self._write_scope():
            self.client.write(path, data, **self._write_options)

    def _mkdir(self, path):
        current = ""
        for part in path.strip("/").split("/"):
            current += "/" + part
            try:
                self.client.ls(current)  # Mount roots already exist and cannot be mkdir'ed.
                continue
            except Exception as exc:
                from fs.agfs_adapter.client import is_agfs_path_missing

                if not is_agfs_path_missing(exc):
                    raise
            with self._write_scope():
                self.client.mkdir(current)

    def merge_nodes(self, records):
        from fs.agfs_adapter.agfs_context_fs import uri_to_path

        for record in records:
            path = self.prefix + uri_to_path(record['uri'])
            names = {entry['name'] for entry in self._ls(path)}
            if '.meta.json' not in names:
                self._mkdir(path)
                self._write_node(path, record)
            else:
                existing = json.loads(self._read(path + '.meta.json'))
                if not isinstance(existing, dict):
                    raise PackageError('invalid AGFS node metadata')
                self._write_node(path, record, existing)

    def _write_node(self, path, record, existing_metadata=None):
        metadata = {**(existing_metadata or {}), **record['metadata'],
                    **{key: record[key] for key in MIRRORS if key in record and key != 'account_id'}}
        for name, field in [('content.md', 'content'), ('.abstract.md', 'abstract'),
                            ('.overview.md', 'overview')]:
            self._write(path + name, record[field].encode('utf-8'))
        if existing_metadata is None:
            self._write(path + '.relations.json', b'[]')
        self._write(path + '.meta.json', json.dumps(metadata, ensure_ascii=False).encode('utf-8'))

    def replace_relations(self, records):
        from fs.agfs_adapter.agfs_context_fs import uri_to_path

        for source, group in groupby(records, key=lambda record: record['from_uri']):
            path = self.prefix + uri_to_path(source) + '.relations.json'
            # The plan supplies the complete edge set for each affected source.
            self._write(path, json.dumps(list(group), ensure_ascii=False).encode('utf-8'))

    def restore(self, kind, records):
        from fs.agfs_adapter.agfs_context_fs import uri_to_path

        if kind == "relations":
            # Inventory orders relations by source URI; read/write once per group.
            for source_uri, group in groupby(records, key=lambda r: r["from_uri"]):
                path = self.prefix + uri_to_path(source_uri) + ".relations.json"
                edges = json.loads(self._read(path))
                edges.extend(group)
                self._write(path, json.dumps(edges, ensure_ascii=False).encode())
            return
        for r in records:
            if kind == "archives":
                r = archive_to_node(r)
            path = self.prefix + uri_to_path(r["uri"])
            self._mkdir(path)
            self._write_node(path, r)


@contextmanager
def storage(cfg, *, agfs_write_scope=None):
    if getattr(cfg, 'shared_spaces_enabled', False):
        from service.migration.shared_storage import SharedStorage
        adapter = SharedStorage(cfg, agfs_write_scope=agfs_write_scope)
    elif cfg.storage_backend == "sql":
        adapter = SQLStorage(cfg)
    elif cfg.storage_backend == "agfs":
        adapter = AGFSStorage(cfg, write_scope=agfs_write_scope)
    else:
        raise PackageError("unsupported storage.backend")
    try:
        yield adapter
    finally:
        adapter.close()
