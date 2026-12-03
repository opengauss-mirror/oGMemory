"""Assemble recovery adapters from a drained instance's actual resources."""
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from service.migration.local_backup import LocalTreeBackup
from service.migration.package import PackageError
from service.migration.resources import agfs_business_roots, sql_business_tables, vector_backup
from service.migration.sql_backup import SQLBackup
from service.migration.tree_backup import AGFSTreeBackup, native_recovery_scope


def _endpoint(value):
    url = urlsplit(value)
    return {'scheme': url.scheme, 'host': url.hostname, 'port': url.port, 'path': url.path}


def _database(value):
    from psycopg2.extensions import parse_dsn
    options = parse_dsn(value or '')
    return {key: options.get(key) for key in ('host', 'hostaddr', 'port', 'dbname', 'service')}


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
        if cfg.vector_db_type == 'opengauss':
            fields.extend(('vector_db_dialect', 'opengauss_table_name'))
        elif cfg.vector_db_type == 'milvus':
            fields.extend(('milvus_collection_name', 'milvus_db_name'))
        elif cfg.vector_db_type == 'chroma':
            fields.append('chroma_collection_name')
    result = {key: getattr(cfg, key) for key in fields}
    result['scope_version'] = 2
    result['attachments'] = str(Path(asset_root).resolve()) if asset_root else None
    if cfg.storage_backend == 'sql' or cfg.graph_backend == 'sql' or cfg.shared_spaces_enabled:
        result['sql'] = _database(cfg.sql_connection_string)
    if not cfg.agfs_retrieval_enabled:
        if cfg.vector_db_type == 'opengauss':
            result['vector_sql'] = _database(cfg.opengauss_connection_string)
        elif cfg.vector_db_type == 'chroma':
            result['chroma_directory'] = str(Path(cfg.chroma_persist_directory).resolve())
        elif cfg.vector_db_type == 'milvus':
            result['milvus'] = _endpoint(cfg.milvus_uri)
    if cfg.storage_backend == 'agfs':
        result.update(agfs_transport=cfg.agfs_transport, agfs_prefix=cfg.agfs_mount_prefix)
        if cfg.agfs_transport != 'native':
            result['agfs'] = _endpoint(cfg.agfs_base_url)
    if cfg.storage_backend == 'agfs' and cfg.agfs_transport == 'native':
        import hashlib
        result['agfs_native'] = dict(
            library=str(Path(cfg.agfs_native_library).resolve()),
            config=str(Path(cfg.agfs_native_config).resolve()),
            config_sha256=hashlib.sha256(Path(cfg.agfs_native_config).read_bytes()).hexdigest())
    if not cfg.retrieval_uses_lexical_projection:
        return result
    lexical = dict(getattr(cfg, 'retrieval_lexical_options', {}) or {})
    connection = lexical.pop('connection_string', None)
    # Provider options are schema-validated by the lexical factory; credentials
    # belong only to its connection field, which is reduced to a locator.
    result['lexical'] = {key: value for key, value in lexical.items() if key == 'table_name' or isinstance(value, (int, float, bool))}
    result['lexical_database'] = _database(connection)
    if not connection:
        if cfg.opengauss_connection_string:
            result['vector_sql'] = _database(cfg.opengauss_connection_string)
        else:
            result['sql'] = _database(cfg.sql_connection_string)
    return result


def _sql_backup(connection_string, tables, lifetime, *, sequences=(), recovery_write_scope=nullcontext):
    import psycopg2

    conn = psycopg2.connect(connection_string, connect_timeout=10)
    lifetime.callback(conn.close)
    names = tables(conn) if callable(tables) else tables
    with conn.cursor() as cur:
        cur.execute('SELECT current_schema()')
        schema = cur.fetchone()[0]
    return SQLBackup(conn, schema, names, sequences=sequences, recovery_write_scope=recovery_write_scope)


def backup_components(cfg, incoming, adapter, indexes, lifetime, *, asset_root=None,
                      recovery_write_scope=nullcontext, sql_recovery_write_scope=nullcontext, agfs_roots=None):
    """Call only after all processes have acknowledged the maintenance drain."""
    result = {}
    if cfg.storage_backend == 'sql':
        result['content'] = _sql_backup(cfg.sql_connection_string, sql_business_tables, lifetime,
                                        recovery_write_scope=partial(sql_recovery_write_scope, 'content'))
    else:
        roots = agfs_business_roots(adapter, incoming) if agfs_roots is None else agfs_roots
        def identity():
            if cfg.agfs_transport == 'native':
                return native_recovery_scope(adapter.prefix)
            return {"endpoint": _endpoint(cfg.agfs_base_url), "prefix": adapter.prefix}
        result['content'] = AGFSTreeBackup(adapter.client, roots, identity, recovery_write_scope=recovery_write_scope)
    if cfg.storage_backend == 'agfs' and cfg.shared_spaces_enabled:
        result['shared_sql'] = _sql_backup(cfg.sql_connection_string, sql_business_tables, lifetime,
                                           recovery_write_scope=partial(sql_recovery_write_scope, 'shared_sql'))
    if indexes.vector is not None:
        result['vectors'] = vector_backup(
            indexes.vector, sql_recovery_write_scope=partial(sql_recovery_write_scope, 'vectors'))
    if indexes.lexical is not None:
        from core.lexical import RecoverableSQLLexicalIndex
        lexical = indexes.lexical
        if not isinstance(lexical, RecoverableSQLLexicalIndex) or not callable(lexical.migration_sql_resources):
            raise PackageError('lexical backend does not expose a recoverable storage scope')
        resources = lexical.migration_sql_resources()
        result['lexical'] = _sql_backup(resources.connection_string, resources.tables, lifetime,
                                        sequences=resources.sequences,
                                        recovery_write_scope=partial(sql_recovery_write_scope, 'lexical'))
    if asset_root:
        result['attachments'] = LocalTreeBackup(asset_root)
    return result
