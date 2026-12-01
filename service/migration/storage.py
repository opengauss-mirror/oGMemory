"""Strict offline canonical storage adapters. Never run extraction or workers."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext
from itertools import chain, groupby
from typing import Protocol

from core.agfs_layout import LEXICAL_OUTBOX_DIR
from fs.sql_adapter.pool import sql_transaction_outcome
from service.migration.package import PackageError
from service.migration.records import (
    ARCHIVE_FIELDS,
    EDGE_FIELDS,
    MIRRORS,
    NODE_FIELDS,
    RUNTIME_META,
    archive_to_node,
    archive_uri,
    identity,
    node_to_archive,
    normalize_archive,
    normalize_node,
    runtime_node,
    write_operation_path,
)


class MigrationStorage(Protocol):
    """Canonical content contract; adapters own layout, permissions and types."""

    backend: str

    def check(self, *, empty: bool = False) -> None: ...
    def description(self) -> dict: ...
    def validate_restore(self, inv) -> None: ...
    def records(self, kind: str) -> Iterator[dict]: ...
    def restore(self, kind: str, records: Iterable[dict]) -> None: ...
    def close(self) -> None: ...


def _stored_edge(edge):
    record = {key: edge[key] for key in EDGE_FIELDS}
    if edge.get("target_created_at") is not None:
        record["target_created_at"] = edge["target_created_at"]
    return record


def _check_session_state(content):
    from service.extraction_recovery_discovery import recovery_discovery_hint

    try:
        hint = recovery_discovery_hint(json.loads(content))
    except (ValueError, TypeError, AttributeError) as exc:
        raise PackageError('cannot inspect session state for unfinished extraction') from exc
    unfinished = {'queued', 'running', 'failed', 'needs_confirmation'}
    if hint.get('agent_turn_pending') or (hint.get('task') or {}).get('status') in unfinished:
        raise PackageError('unfinished session extraction; finish or resolve it before migration')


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
            privilege = (
                "rolsuper OR rolsystemadmin" if self.dialect.name == "opengauss" else "rolsuper"
            )
            with self.conn.cursor() as cur:
                cur.execute(f"SELECT {privilege} FROM pg_roles WHERE rolname = current_user")
                if not cur.fetchone()[0]:
                    raise PackageError(
                        "all-account SQL migration requires a database administrator with RLS bypass"
                    )
            if not self._snapshot:
                # End the read-only privilege probe so concurrent initializers
                # can use the idle-connection schema lock and retry path.
                self.conn.rollback()
                ensure_schema(self.conn, self.dialect)
        except Exception:
            self.conn.close()
            raise

    def validate_restore(self, inv):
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
        with self.conn.cursor(name="migration_" + table) as cur:
            cur.itersize = 256
            cur.execute(f"SELECT {','.join(columns)} FROM {table} {where}")
            for row in cur:
                yield dict(zip(columns, row, strict=True))

    def check(self, *, empty=False):
        if empty and self.cfg.scene_enabled:
            raise PackageError("scene extensions are not supported by migration v1")
        with self.conn.cursor() as cur:
            cur.execute("SELECT tablename FROM pg_tables WHERE schemaname=current_schema()")
            tables = {r[0] for r in cur}
            unsupported = {
                "graph_nodes",
                "graph_edges",
                "scene_scopes",
                "scene_snapshot_history",
                "skill_candidates",
                "skill_candidate_evidence",
                "skill_example_evidence",
                "tool_result_artifacts", "spaces", "space_items", "space_jobs",
            }
            for table in sorted(tables & unsupported):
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

    def records(self, kind):
        if kind == "nodes":
            for r in self._rows("context_nodes", NODE_FIELDS):
                if runtime_node(r):
                    parts = identity(r['uri'])[1]
                    if (getattr(self, 'content_snapshot', False) and len(parts) == 3
                            and parts[0] == 'sessions' and parts[2] in {'state', 'state.json'}):
                        _check_session_state(r['content'])
                    continue
                if identity(r["uri"])[1][0] == "sessions":
                    raise PackageError(
                        "SQL archive stored in context_nodes; reconcile duplicate layouts first"
                    )
                yield normalize_node(r)
        elif kind == "archives":
            for r in self._rows("session_archives", ARCHIVE_FIELDS):
                yield normalize_archive(r)
        else:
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
        self._finish_read()

    def merge_nodes(self, records):
        """Apply planned changes under exclusive maintenance; preserve runtime metadata."""
        from psycopg2.extras import Json

        with sql_transaction_outcome(self.conn) as commit:
            columns = [key for key in NODE_FIELDS if key not in {'uri', 'account_id'}]
            for record in records:
                with self.conn.cursor() as cur:
                    cur.execute("SELECT set_config('app.account_id', %s, true)", (record['account_id'],))
                    assignments = ','.join(
                        'metadata=metadata || %s::jsonb' if key == 'metadata' else f'{key}=%s'
                        for key in columns)
                    values = [Json(record[key]) if key == 'metadata' else record[key] for key in columns]
                    cur.execute(f'UPDATE context_nodes SET {assignments} WHERE uri=%s AND account_id=%s',
                                [*values, record['uri'], record['account_id']])
                    updated = cur.rowcount
                if not updated:
                    self._restore('nodes', [record], commit=commit)
                    commit()

    def replace_relations(self, records):
        # Existing rows own projections and must survive the mirror update.
        with sql_transaction_outcome(self.conn) as commit:
            self._restore("relations", records, commit=commit, preserve_existing_edges=True)

    def restore(self, kind, records, *, preserve_existing_edges=False):
        with sql_transaction_outcome(self.conn) as commit:
            self._restore(kind, records, commit=commit, preserve_existing_edges=preserve_existing_edges)

    def _restore(self, kind, records, *, commit, preserve_existing_edges=False):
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
                if preserve_existing_edges:
                    account = identity(source)[0]
                    cur.execute("SELECT set_config('app.account_id', %s, true)", (account,))
                    cur.execute("SELECT relations FROM context_nodes WHERE account_id=%s AND uri=%s "
                                "AND NOT EXISTS (SELECT 1 FROM relation_edges WHERE account_id=%s AND from_uri=%s)",
                                (account, source, account, source))
                    legacy = cur.fetchone()
                    if legacy and legacy[0]:
                        group = chain((_stored_edge(edge) for edge in legacy[0]), group)
                for record in group:
                    r = dict(record)
                    if kind == "relations":
                        r["account_id"] = identity(r["from_uri"])[0]
                        if not preserve_existing_edges:
                            edges.append(record)
                    cur.execute("SELECT set_config('app.account_id', %s, true)", (r["account_id"],))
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
                    if n % 256 == 0:
                        commit()
                if kind == "relations":
                    # The final insert may have committed and reset the tenant setting.
                    account = identity(source)[0]
                    cur.execute("SELECT set_config('app.account_id', %s, true)", (account,))
                    if preserve_existing_edges:
                        cur.execute(f"SELECT {','.join(EDGE_FIELDS)} FROM relation_edges "
                                    "WHERE account_id=%s AND from_uri=%s ORDER BY to_uri,relation_type",
                                    (account, source))
                        edges = [dict(zip(EDGE_FIELDS, row, strict=True)) for row in cur.fetchall()]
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
        from pyagfs.client import AGFSClient as HTTPClient

        self.cfg = cfg
        from pyagfs import AGFSClient

        self._owns_client = client is None
        from service.migration.snapshot import source_snapshot_reader_path
        reader_path = source_snapshot_reader_path.get()
        if client is None and reader_path is not None:
            from service.migration.agfs_snapshot import AGFSSnapshotReader

            client = AGFSSnapshotReader(cfg, reader_path)
        self.client = client if client is not None else create_agfs_client(cfg, http_client_class=AGFSClient)
        self.prefix = cfg.agfs_mount_prefix.rstrip("/")
        self._write_scope = write_scope or nullcontext
        # A later HTTP success/rejection cannot settle an earlier timed-out PUT.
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
            from fs.agfs_adapter.agfs_context_fs import _is_not_found_error

            if _is_not_found_error(exc):
                return []
            raise

    def _walk(self, path, *, include_runtime=False):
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
                    if '.meta.json' in names:
                        lock_named_nodes.add(name)
                    elif not names or self._is_coordination_directory(child, names):
                        continue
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
                    _check_session_state(self._read(path + '/content.md'))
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
                if len(parts) == 2 and name in self.RUNTIME_DIRS:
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
                yield from self._walk(path + "/" + name, include_runtime=include_runtime)

    def _is_coordination_directory(self, path, names):
        from fs.agfs_adapter.agfs_context_fs import (
            RESOURCE_LOCK_KIND, RESOURCE_LOCK_MARKER, resource_mutation_lock_path, uri_to_path,
        )

        if RESOURCE_LOCK_MARKER not in names:
            return False
        try:
            marker = json.loads(self._read(path + '/' + RESOURCE_LOCK_MARKER))
        except Exception as exc:
            if self._missing(exc):
                return not self._ls(path)
            raise
        if not isinstance(marker, dict) or marker.get('kind') != RESOURCE_LOCK_KIND:
            return False
        token, uri = marker.get('owner_token'), marker.get('uri')
        if not isinstance(token, str) or re.fullmatch('[0-9a-f]{32}', token) is None or not isinstance(uri, str):
            return False
        expected = resource_mutation_lock_path(self.prefix + uri_to_path(uri))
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
        self._check_skill_data()
        # Consume the scan before publishing a package or writing a target.
        for _ in self._walk(self.prefix + "/accounts", include_runtime=empty):
            if empty:
                raise PackageError("target storage is not empty")

    def validate_restore(self, inv):
        from fs.agfs_adapter.agfs_context_fs import uri_to_path

        # AGFS localfs uses filesystem names, whose capacity is measured in
        # bytes rather than the character limits of SQL identity columns.
        for kind in ("nodes", "archives"):
            for record in inv.records(kind):
                uri = archive_uri(record) if kind == "archives" else record["uri"]
                path = self.prefix + uri_to_path(uri)
                if any(len(part.encode("utf-8")) > 255 for part in path.split("/")):
                    raise PackageError("AGFS target path component exceeds 255 UTF-8 bytes")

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
        from fs.agfs_adapter.agfs_context_fs import uri_to_path

        for path, meta in self._walk(self.prefix + "/accounts"):
            r = self._node(path, meta)
            is_archive = identity(r["uri"])[1][0] == "sessions" and r["category"] == "history"
            if kind == "nodes" and not is_archive:
                yield normalize_node(r)
            elif kind == "archives" and is_archive:
                yield node_to_archive(r)
            elif kind == "relations":
                names = {e["name"] for e in self._ls(path)}
                if ".relations.json" in names:
                    edges = json.loads(self._read(path + "/.relations.json"))
                    if not isinstance(edges, list):
                        raise PackageError("invalid relations file")
                    for edge in edges:
                        identity(edge["from_uri"])
                        source_path = self.prefix + uri_to_path(edge["from_uri"])
                        if source_path.rstrip("/") != path.rstrip("/"):
                            raise PackageError("relation source differs from owning node")
                        yield _stored_edge(edge)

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
                from fs.agfs_adapter.agfs_context_fs import _is_not_found_error

                if not _is_not_found_error(exc):
                    raise
            with self._write_scope():
                self.client.mkdir(current)

    def merge_nodes(self, records):
        from fs.agfs_adapter.agfs_context_fs import uri_to_path

        for record in records:
            path = self.prefix + uri_to_path(record['uri'])
            names = {entry['name'] for entry in self._ls(path)}
            if '.meta.json' not in names:
                self.restore('nodes', [record])
                continue
            old = json.loads(self._read(path + '.meta.json'))
            meta = {**old, **record['metadata'],
                    **{key: record[key] for key in MIRRORS if key in record and key != 'account_id'}}
            for name, text in [('content.md', record['content']), ('.abstract.md', record['abstract']),
                               ('.overview.md', record['overview']),
                               ('.meta.json', json.dumps(meta, ensure_ascii=False))]:
                self._write(path + name, text.encode('utf-8'))

    def replace_relations(self, records):
        from fs.agfs_adapter.agfs_context_fs import uri_to_path

        for source, group in groupby(records, key=lambda record: record['from_uri']):
            directory = self.prefix + uri_to_path(source)
            path = directory + '.relations.json'
            names = {entry['name'] for entry in self._ls(directory.rstrip('/'))}
            existing = json.loads(self._read(path)) if '.relations.json' in names else ()
            edges = {}
            for edge in chain(existing, group):
                key = (edge['to_uri'], edge['relation_type'], edge.get('target_created_at'))
                edges.setdefault(key, edge)
            self._write(path, json.dumps(list(edges.values()), ensure_ascii=False).encode('utf-8'))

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
            meta = {**r["metadata"], **{k: r[k] for k in MIRRORS if k in r and k != "account_id"}}
            for name, value in [
                ("content.md", r["content"]),
                (".abstract.md", r["abstract"]),
                (".overview.md", r["overview"]),
                (".relations.json", "[]"),
                (".meta.json", json.dumps(meta, ensure_ascii=False)),
            ]:
                self._write(path + name, value.encode("utf-8"))


@contextmanager
def storage(cfg, *, agfs_write_scope=None):
    if getattr(cfg, 'shared_spaces_enabled', False):
        raise PackageError('shared-space migration is not supported')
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
