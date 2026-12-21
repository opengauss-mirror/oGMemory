"""Choose the whole shared-space collection, never merge individual spaces."""
from service.migration.package import PackageError
from service.migration.space_catalog import SpaceCatalog
from service.migration.space_reasons import SpaceSkipReason


def select_spaces(manifest, spaces, cfg, adapter, existing, vector):
    count = spaces.count()
    nodes = spaces.node_count()
    report = {'spaces': count, 'nodes': nodes, 'action': 'none', 'reason': None}
    if not count:
        return report
    reason = None
    if not getattr(cfg, 'shared_spaces_enabled', False):
        reason = SpaceSkipReason.DISABLED.value
    elif manifest['source_backend'] != adapter.backend:
        reason = SpaceSkipReason.CONTENT_BACKEND.value
    else:
        catalog = SpaceCatalog(adapter)
        try:
            fingerprints = catalog.import_fingerprints()
        except PackageError:
            reason = SpaceSkipReason.SCHEMA.value
        else:
            source = manifest['shared_spaces']
            if source['database_type'] != adapter.dialect.name:
                reason = SpaceSkipReason.DATABASE.value
            elif source['schema_sha256'] not in fingerprints:
                reason = SpaceSkipReason.SCHEMA.value
        if reason is None:
            count_vectors = None if vector is None else getattr(vector, 'migration_record_count', vector.count)
            if (existing.has_records() or next(catalog.records(), None) is not None
                    or (count_vectors is not None and count_vectors())):
                reason = SpaceSkipReason.NOT_EMPTY.value
            else:
                reason = spaces.target_identity_error(adapter.conn)
    return {**report, 'action': 'skipped' if reason else 'import', 'reason': reason}


def confirm_selection(current, confirmed):
    if current['spaces'] and current != confirmed:
        raise PackageError('shared-space migration selection changed; run preflight and confirm again')
