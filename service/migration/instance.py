"""Migration execution for services registered in the local instance gate."""
from service.migration.engine import MigrationService
from service.migration.maintenance import MaintenanceError
from service.migration.snapshot import SourceSnapshot


class InstanceMigration:
    def __init__(self, service, *, asset_root=None, timeout=30):
        participant = getattr(service, '_migration_participant', None)
        if participant is None:
            raise MaintenanceError('server is not registered for coordinated migration')
        self.cfg = service._cfg
        self.gate = participant.store
        self.asset_root = asset_root
        self.timeout = timeout

    def export(self, destination, *, task, progress=lambda **kw: None):
        snapshot = SourceSnapshot(self.gate, task, timeout=self.timeout)
        engine = MigrationService(self.cfg, asset_root=self.asset_root, snapshot_scope=snapshot.scope)
        result = engine.export(destination, progress)
        return {**result, 'snapshot_at': snapshot.timestamp}
