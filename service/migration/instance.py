"""Migration execution for services registered in the local instance gate."""
from contextlib import ExitStack, contextmanager
from functools import partial, wraps
from pathlib import Path

from fs.agfs_adapter.client import confirmed_rejection
from fs.sql_adapter.pool import sql_write_settled
from providers.unified_config import DEFAULT_MIGRATION_SNAPSHOT_TIMEOUT_SECONDS
from providers.vector_index.factory import canonical_vector_name
from service.migration.bundle import backup_components, configuration_binding
from service.migration.confirmation import PreflightConfirmation
from service.migration.description import validate_instance_features
from service.migration.engine import MigrationService
from service.migration.maintenance import MaintenanceError
from service.migration.package import PackageError
from service.migration.rebuild import Rebuilder
from service.migration.recovery import RecoveryImport
from service.migration.snapshot import SourceSnapshot
from service.migration.storage import storage


class InstanceMigration:
    def __init__(self, service, *, asset_root=None, timeout=None):
        participant = getattr(service, '_migration_participant', None)
        if participant is None:
            raise MaintenanceError('server is not registered for coordinated migration')
        self.service = service
        self.cfg = service._cfg
        self.gate = participant.store
        self.workspace = self.gate.workspace
        self.asset_root = asset_root
        self.timeout = 30 if timeout is None else timeout
        self.snapshot_timeout = (getattr(self.cfg, "migration_snapshot_timeout_seconds",
                                         DEFAULT_MIGRATION_SNAPSHOT_TIMEOUT_SECONDS) if timeout is None else timeout)

    def export(self, destination, *, task, progress=lambda **kw: None):
        snapshot = SourceSnapshot(self.gate, task, timeout=self.snapshot_timeout)
        engine = MigrationService(self.cfg, asset_root=self.asset_root, snapshot_scope=snapshot.scope)
        result = engine.export(destination, progress)
        return {**result, 'snapshot_at': snapshot.timestamp}

    def _validate_attachment_scope(self):
        if not self.asset_root:
            return
        attachments = Path(self.asset_root).resolve()
        reserved = [(self.workspace.resolve(), 'migration workspace')]
        if not self.cfg.agfs_retrieval_enabled:
            backend = canonical_vector_name(self.cfg.vector_db_type)
            if backend == 'chroma':
                reserved.append((Path(self.cfg.chroma_persist_directory).resolve(), 'Chroma storage'))
            elif backend == 'faiss':
                reserved.append((Path(self.cfg.faiss_persist_directory).expanduser().resolve(), 'FAISS storage'))
        for path, name in reserved:
            if attachments.is_relative_to(path) or path.is_relative_to(attachments):
                raise PackageError(f'attachment directory overlaps {name}')

    def preview(self, source):
        self._validate_attachment_scope()
        # Reuse the registered native clients until the import drain closes them.
        @contextmanager
        def indexes():
            from types import SimpleNamespace
            lexical = None
            if getattr(self.cfg, "retrieval_uses_lexical_projection", False):
                lexical = self.service._get_shared_projection_index().lexical_index
            if getattr(self.cfg, "agfs_retrieval_enabled", False):
                yield SimpleNamespace(vector=None, embedder=None, lexical=lexical)
                return
            yield SimpleNamespace(vector=self.service._get_shared_vector_index(),
                                  embedder=self.service._get_shared_embedder(), lexical=lexical)
        with self.service._admission.scope(write=True), self.gate.receipt_lookup() as applied:
            return MigrationService(self.cfg, asset_root=self.asset_root).preview(source, indexes=indexes, applied=applied)

    def _track(self, obj, names, task, *, component, settled=lambda exc: False):
        for name in names:
            original = getattr(obj, name)
            @wraps(original)
            def call(*args, _original=original, _operation=f"{component}:{name}", **kwargs):
                with self.gate.mutation(task, component=_operation, settled=settled):
                    return _original(*args, **kwargs)
            setattr(obj, name, call)
        return obj

    @contextmanager
    def _execution(self, task):
        self._validate_attachment_scope()
        binding = configuration_binding(self.cfg, self.asset_root)
        with ExitStack() as resources:
            adapter = indexes = None

            @contextmanager
            def adapter_factory(cfg):
                nonlocal adapter
                agfs_write = partial(self.gate.mutation, task, settled=confirmed_rejection, component="agfs-import")
                adapter = resources.enter_context(storage(cfg, agfs_write_scope=agfs_write))
                if adapter.backend == 'sql' or cfg.shared_spaces_enabled:
                    self._track(adapter, ('merge_nodes', 'restore', 'replace_relations'), task,
                                component='sql-content', settled=sql_write_settled)
                if cfg.shared_spaces_enabled:
                    self._track(adapter, ('restore_space_catalog', 'publish_space_projections'), task,
                                component='shared-catalog', settled=sql_write_settled)
                yield adapter

            def index_factory(cfg):
                nonlocal indexes
                defer_close = partial(self.service._migration_participant.defer_close, task)
                graph_commit = partial(self.gate.mutation, task, component='graph-sql',
                                       settled=sql_write_settled)
                indexes = Rebuilder(cfg, defer_close=defer_close, graph_commit_scope=graph_commit)
                resources.callback(indexes.close)
                if indexes.vector is not None:
                    self._track(indexes.vector, ('upsert', 'delete'), task, component='vector',
                                settled=sql_write_settled)
                if indexes.lexical is not None:
                    self._track(indexes.lexical, ('begin_rebuild', 'replace_scopes', 'abort_rebuild'),
                                task, component='lexical', settled=sql_write_settled)
                return indexes

            def quiesce():
                self.gate.wait_drained(task, self.timeout)
                return True

            def refresh():
                # Includes backup SQL connections; no migration-owned native
                # client may remain open when business caches reopen.
                resources.close()

            def components(incoming, *, agfs_roots=None):
                nonlocal adapter, indexes
                if adapter is None:
                    resources.enter_context(adapter_factory(self.cfg))
                if indexes is None:
                    index_factory(self.cfg)
                def agfs_restore(operation):
                    return self.gate.mutation(task, component=f"agfs-restore:{operation}",
                                              settled=confirmed_rejection)
                def sql_restore(component):
                    return self.gate.mutation(
                        task, component=f"sql-restore:{component}",
                        settled=sql_write_settled,
                    )

                return backup_components(self.cfg, incoming, adapter, indexes, resources,
                                         asset_root=self.asset_root, recovery_write_scope=agfs_restore,
                                         sql_recovery_write_scope=sql_restore, agfs_roots=agfs_roots)

            def restore_components(saved):
                roots = saved['content']['roots'] if self.cfg.storage_backend == 'agfs' else None
                return components(None, agfs_roots=roots)

            @contextmanager
            def recovery_factory(request_identity, incoming):
                yield RecoveryImport(
                    self.gate, self.workspace / 'backups',
                    lambda: components(incoming),
                    quiesce=quiesce, refresh=refresh, request_identity=request_identity,
                    resource_binding=binding, restore_components=restore_components,
                )

            engine = MigrationService(self.cfg, adapter_factory=adapter_factory, index_factory=index_factory,
                                      asset_root=self.asset_root)
            yield engine, recovery_factory

    def merge(self, source, *, task, progress=lambda **kw: None, confirmation=None, **preflight_fields):
        confirmation = PreflightConfirmation.resolve(confirmation, preflight_fields)
        with self._execution(task) as (engine, factory):
            return engine.merge(source, task=task, recovery_factory=factory,
                                llm=self.service.get_llm(), progress=progress,
                                confirmation=confirmation, timeout=self.timeout)

    def recover(self, *, task, progress=lambda **kw: None):
        validate_instance_features(self.cfg)
        with self._execution(task) as (_, factory), factory(None, None) as recovery:
            return recovery.recover(task, progress=progress, timeout=self.timeout)
