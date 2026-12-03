"""Migration content adapter for SQL catalogs used by shared-space deployments."""
from contextlib import contextmanager, nullcontext

from service.migration.records import NODE_FIELDS, normalize_node
from service.migration.storage import AGFSStorage, SQLStorage


def portable_space_node(record):
    # Projection readiness belongs to the target; source jobs are not migrated.
    runtime = {'shared_projection_ready', 'indexed_content_rev',
               'shared_projection_event_id', 'job_id'}
    return {**record, 'metadata': {key: value for key, value in record['metadata'].items()
                                 if key not in runtime}}


class SharedBodyClient:
    """Settle each remote mutation before the bridge performs any readback."""
    def __init__(self, files, mutation):
        self.files = files
        self.mutation = mutation

    def read(self, path):
        return self.files._read(path)

    def mkdir(self, path):
        return self.files._mkdir(path)

    def write(self, path, data):
        return self.files._write(path, data)

    def mv(self, source, destination):
        with self.mutation():
            return self.files.client.mv(source, destination)

    def rm(self, path, *, recursive=False):
        with self.mutation():
            return self.files.client.rm(path, recursive=recursive)


class SharedStorage(SQLStorage):
    """Use the same SQL catalog and optional immutable AGFS bodies as the service."""

    supported_extra_tables = frozenset({'spaces', 'space_items', 'space_jobs'})
    snapshot_events = (*SQLStorage.snapshot_events, 'DELETE_CONTEXT')

    def __init__(self, cfg, *, agfs_write_scope=None):
        self.bridge = self.pool = self.files = None
        self.agfs_write_scope = agfs_write_scope or nullcontext
        super().__init__(cfg)
        self.backend = cfg.storage_backend
        try:
            if self.backend == 'agfs':
                self.files = AGFSStorage(cfg, write_scope=agfs_write_scope)
                self.client, self.prefix = self.files.client, self.files.prefix
        except BaseException:
            self.close()
            raise

    def check(self, *, empty=False):
        if empty:
            from service.migration.package import PackageError
            raise PackageError('shared-space targets require online import')
        super().check()

    @contextmanager
    def node_transaction(self):
        from fs.sql_adapter.pool import sql_transaction_outcome

        with sql_transaction_outcome(self.conn), self.conn.cursor() as cur:
            cur.execute("SELECT tgenabled FROM pg_trigger WHERE tgrelid='context_nodes'::regclass "
                        "AND tgname='ogmemory_space_source_revision'")
            row = cur.fetchone()
            enabled = row is not None and row[0] == 'O'
            if enabled:
                cur.execute('ALTER TABLE context_nodes DISABLE TRIGGER ogmemory_space_source_revision')
            yield lambda: None
            if enabled:
                cur.execute('ALTER TABLE context_nodes ENABLE TRIGGER ogmemory_space_source_revision')

    def _rows(self, table, columns, where=''):
        if table == 'context_nodes' and tuple(columns) == NODE_FIELDS and not where:
            where = "WHERE owner_space NOT LIKE 'space:%'"
        for row in super()._rows(table, columns, where):
            if table == 'context_nodes' and tuple(columns) == NODE_FIELDS:
                if self.files is not None and not row['metadata'].get('agfs_purged'):
                    from fs.agfs_adapter.space_bridge import load_shared_row
                    load_shared_row(row, self.prefix, self.files._read)
                row['metadata'] = {key: value for key, value in row['metadata'].items()
                                   if key != 'agfs_content'}
            yield row

    def records(self, kind):
        if kind == 'space_nodes':
            for row in self._rows('context_nodes', NODE_FIELDS, "WHERE owner_space LIKE 'space:%'"):
                yield portable_space_node(normalize_node(row))
            self._finish_read()
            return
        for row in super().records(kind):
            if kind != 'nodes' or not row['owner_space'].startswith('space:'):
                yield row

    def _stage(self, records):
        for record in records:
            if self.files is None or record['metadata'].get('agfs_purged'):
                yield record
            else:
                if self.bridge is None:
                    from fs.agfs_adapter.space_bridge import AGFSSpaceBridge
                    from fs.sql_adapter.pool import SharedConnectionPool
                    self.pool = SharedConnectionPool(self.cfg.sql_connection_string, pool_size=1, dialect=self.dialect)
                    self.bridge = AGFSSpaceBridge(self.pool, SharedBodyClient(self.files, self.agfs_write_scope), self.prefix)
                pointer = self.bridge.store_shared(record['uri'], record['content'],
                                                   record['abstract'], record['overview'], record['metadata'])
                yield {**record, 'metadata': {**record['metadata'], **pointer}}

    def restore(self, kind, records):
        if kind in {'nodes', 'space_nodes'}:
            if kind == 'space_nodes':
                records = (portable_space_node(record) for record in records)
            with self.node_transaction() as commit:
                self._restore('nodes', self._stage(records), commit=commit)
        else:
            super().restore(kind, records)

    def publish_space_projections(self, records, vector):
        """Mark target projections ready only after readback, under maintenance."""
        from psycopg2.extras import Json

        from service.migration.package import PackageError
        from service.migration.rebuild import verify_node_projection

        from fs.sql_adapter.pool import sql_transaction_outcome

        with sql_transaction_outcome(self.conn), self.conn.cursor() as cur:
            for record in records:
                if not verify_node_projection(vector, record):
                    continue
                cur.execute("SELECT set_config('app.account_id',%s,true)", (record['account_id'],))
                cur.execute("UPDATE context_nodes SET metadata=metadata || %s::jsonb "
                            "WHERE uri=%s AND account_id=%s AND owner_space=%s AND version=%s",
                            (Json({'shared_projection_ready': True,
                                   'indexed_content_rev': record['version']}),
                             record['uri'], record['account_id'], record['owner_space'], record['version']))
                if cur.rowcount != 1:
                    raise PackageError('shared-space content changed before projection verification')

    def merge_nodes(self, records):
        super().merge_nodes(self._stage(records))

    def restore_space_catalog(self, spaces):
        from service.migration.space_catalog import SpaceCatalog
        SpaceCatalog(self).restore(spaces.rows, validate_identities=spaces.target_identity_error)

    def verify_space_catalog(self, expected_inventory):
        import json
        import tempfile
        from pathlib import Path

        from service.migration.package import PackageError
        from service.migration.space_catalog import COLUMNS, SpaceCatalog, record_key
        from service.migration.space_inventory import SpaceInventory

        with tempfile.TemporaryDirectory() as root:
            actual = SpaceInventory(Path(root) / 'actual.sqlite', SpaceCatalog(self).records())
            try:
                for table in COLUMNS:
                    expected_count = 0
                    for record in expected_inventory.rows(table):
                        expected_count += 1
                        expected = dict(record)
                        if table == 'space_rules' and expected['state'] == 'ACTIVE':
                            expected['state'] = 'PAUSED'
                        if table == 'space_rule_revisions':
                            rule = expected_inventory._find('space_rules', record)
                            if expected['rule_rev'] == rule['rule_rev'] and rule['state'] == 'ACTIVE':
                                expected['state'] = 'PAUSED'
                        found = actual.db.execute('SELECT body FROM catalog WHERE kind=? AND key=?',
                                                  (table, record_key(table, record))).fetchone()
                        if found is None or json.loads(found[0]) != expected:
                            raise PackageError('restored shared-space catalog differs from package')
                    if actual.db.execute('SELECT count(*) FROM catalog WHERE kind=?', (table,)).fetchone()[0] != expected_count:
                        raise PackageError('restored shared-space catalog count differs from package')
            finally:
                actual.close()

    def _ls(self, path):
        return self.files._ls(path)

    def _mkdir(self, path):
        return self.files._mkdir(path)

    def close(self):
        if self.bridge is not None:
            self.bridge.close()
        if self.pool is not None:
            self.pool.close_all()
        if self.files is not None:
            self.files.close()
        super().close()
