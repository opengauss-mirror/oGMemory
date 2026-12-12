"""Assemble recovery adapters from a drained instance's actual resources."""
from contextlib import nullcontext
from functools import partial
from pathlib import Path

from core.connection_locator import endpoint_locator, sql_locator
from providers.vector_index.factory import vector_migration_binding
from service.migration.local_backup import LocalTreeBackup
from service.migration.package import PackageError
from service.migration.resources import agfs_business_roots, sql_business_tables, vector_backup
from service.migration.tree_backup import AGFSTreeBackup, native_recovery_scope


def configuration_binding(cfg, asset_root):
    fields = ['retrieval_mode', 'storage_backend', 'shared_spaces_enabled', 'graph_backend',
              'retrieval_hybrid_enabled', 'retrieval_lexical_provider']
    if cfg.storage_backend == 'sql' or cfg.graph_backend == 'sql' or cfg.shared_spaces_enabled:
        fields.append('sql_dialect')
    if cfg.graph_backend == 'sql':
        fields.extend(('graph_edge_embedding_profile', 'graph_projection_representation'))
    if cfg.agfs_retrieval_enabled:
        fields.extend(('retrieval_agfs_fts_enabled', 'retrieval_agfs_fts_ranker'))
    else:
        fields.extend(('vector_db_type', 'provider', 'embedding_provider', 'opengauss_dimension',
                       'embedding_multimodal', 'embedding_max_input_chars'))
        provider = cfg.embedding_provider or cfg.provider
        if provider == 'st':
            fields.append('st_model')
        elif provider in {'openai', 'openai-cached'}:
            fields.append('openai_embedding_model')
    result = {key: getattr(cfg, key) for key in fields}
    result['scope_version'] = 2
    result['attachments'] = str(Path(asset_root).resolve()) if asset_root else None
    if cfg.storage_backend == 'sql' or cfg.graph_backend == 'sql' or cfg.shared_spaces_enabled:
        result['sql'] = sql_locator(cfg.sql_connection_string)
    if cfg.storage_backend == 'agfs':
        result.update(agfs_transport=cfg.agfs_transport, agfs_prefix=cfg.agfs_mount_prefix)
        if cfg.agfs_transport != 'native':
            result['agfs'] = endpoint_locator(cfg.agfs_base_url)
    if cfg.storage_backend == 'agfs' and cfg.agfs_transport == 'native':
        import hashlib
        result['agfs_native'] = dict(
            library=str(Path(cfg.agfs_native_library).resolve()),
            config=str(Path(cfg.agfs_native_config).resolve()),
            config_sha256=hashlib.sha256(Path(cfg.agfs_native_config).read_bytes()).hexdigest())
    if cfg.retrieval_uses_lexical_projection:
        lexical = dict(getattr(cfg, 'retrieval_lexical_options', {}) or {})
        connection = lexical.pop('connection_string', None)
        lexical.pop('schema_connection_string', None)
        # Provider options are schema-validated by the lexical factory; credentials
        # belong only to its connection field, which is reduced to a locator.
        result['lexical'] = {key: value for key, value in lexical.items() if key == 'table_name' or isinstance(value, (int, float, bool))}
        result['lexical_database'] = sql_locator(connection)
        if not connection:
            if cfg.opengauss_connection_string:
                result['vector_sql'] = sql_locator(cfg.opengauss_connection_string)
            else:
                result['sql'] = sql_locator(cfg.sql_connection_string)
    if not cfg.agfs_retrieval_enabled:
        binding = vector_migration_binding(cfg.vector_db_type)
        if binding is None:
            raise PackageError("target vector backend has no registered migration binding")
        locator = binding(cfg)
        if not locator or any(key in result and result[key] != value for key, value in locator.items()):
            raise PackageError("invalid vector migration resource binding")
        result.update(locator)
    return result


def _sql_backup(connection_string, tables, lifetime, *, sequences=(), recovery_write_scope=nullcontext):
    import psycopg2

    from service.migration.sql_backup import SQLBackup

    conn = psycopg2.connect(connection_string, connect_timeout=10)
    lifetime.callback(conn.close)
    names = tables(conn) if callable(tables) else tables
    with conn.cursor() as cur:
        cur.execute('SELECT current_schema()')
        schema = cur.fetchone()[0]
    return SQLBackup(conn, schema, names, sequences=sequences, recovery_write_scope=recovery_write_scope)


def _sql_components(cfg, indexes, lifetime, recovery_scope):
    result = {}
    if cfg.storage_backend == 'sql':
        key = 'content'
    elif getattr(cfg, 'shared_spaces_enabled', False):
        key = 'shared_sql'
    else:
        key = None
    if key is not None:
        result[key] = _sql_backup(cfg.sql_connection_string, sql_business_tables, lifetime,
                                  recovery_write_scope=partial(recovery_scope, key))

    lexical = getattr(indexes, 'lexical', None)
    if lexical is not None:
        from core.lexical import RecoverableSQLLexicalIndex

        if not isinstance(lexical, RecoverableSQLLexicalIndex) or not callable(lexical.migration_sql_resources):
            raise PackageError('lexical backend does not expose a recoverable storage scope')
        resources = lexical.migration_sql_resources()
        result['lexical'] = _sql_backup(resources.connection_string, resources.tables, lifetime,
                                        sequences=resources.sequences,
                                        recovery_write_scope=partial(recovery_scope, 'lexical'))
    return result


def check_sql_recovery(cfg, indexes, lifetime):
    for name, component in _sql_components(cfg, indexes, lifetime, nullcontext).items():
        try:
            component.check_compatibility()
        except PackageError as exc:
            raise PackageError(f"{name}: {exc}") from exc
    vector = indexes.vector
    if getattr(vector, 'migration_backup_format', None) == 'sql-table':
        try:
            vector_backup(vector).check_sql_compatibility()
        except PackageError as exc:
            raise PackageError(f"vectors: {exc}") from exc


def backup_components(cfg, incoming, adapter, indexes, lifetime, *, asset_root=None,
                      recovery_write_scope=nullcontext, sql_recovery_write_scope=nullcontext, agfs_roots=None):
    """Call only after all processes have acknowledged the maintenance drain."""
    sql_components = _sql_components(cfg, indexes, lifetime, sql_recovery_write_scope)
    lexical = sql_components.pop('lexical', None)
    result = {}
    if cfg.storage_backend != 'sql':
        roots = agfs_business_roots(adapter, incoming) if agfs_roots is None else agfs_roots
        def identity():
            if cfg.agfs_transport == 'native':
                return native_recovery_scope(adapter.prefix)
            return {"endpoint": endpoint_locator(cfg.agfs_base_url), "prefix": adapter.prefix}
        result['content'] = AGFSTreeBackup(adapter.client, roots, identity, recovery_write_scope=recovery_write_scope)
    result.update(sql_components)
    if indexes.vector is not None:
        result['vectors'] = vector_backup(
            indexes.vector, sql_recovery_write_scope=partial(sql_recovery_write_scope, 'vectors'))
    if lexical is not None:
        result['lexical'] = lexical
    if asset_root:
        result['attachments'] = LocalTreeBackup(asset_root)
    return result
