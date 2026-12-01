"""MemoryService lifecycle callbacks used by a registered migration participant."""
import time

from service.migration.maintenance import MaintenanceError


class ServiceLifecycle:
    def __init__(self, service, *, timeout=30):
        self.service = service
        self.timeout = timeout
        self.restart_outbox = False
        self.restart_code_sync = False
        self.restart_scene = False

    def pause(self):
        service = self.service
        deadline = time.monotonic() + self.timeout

        def remaining():
            return max(0, deadline - time.monotonic())

        self.restart_outbox = self.restart_outbox or service._outbox_thread is not None
        manager = service._scene_manager
        self.restart_scene = self.restart_scene or (manager is not None and manager.running)
        sync = service._code_workspace_sync_service
        self.restart_code_sync = self.restart_code_sync or getattr(sync, '_scheduler', None) is not None
        if not service._drain_service_resources(remaining):
            return False
        service._checkpoint_sessions_for_maintenance()
        # Migration needs to invalidate native clients before another process opens them.
        if service._projection_index is not None and service._lexical_index is not None:
            if not service._projection_index.close(timeout=remaining()):
                return False
        vector = service._vector_index
        if vector is not None:
            release = getattr(vector, 'release_for_migration', None) or getattr(vector, 'close', None)
            if callable(release) and release() is False:
                return False
        return time.monotonic() <= deadline

    def refresh(self):
        service = self.service
        active = service._admission.store.status()
        if active is None:
            raise MaintenanceError('cache refresh requires active maintenance')
        outcome = service._admission.store.outcome(active["id"]) or {}
        service._refresh_migration_resources(data_changed=outcome.get("phase") in {"succeeded", "restored"})

    def resume(self):
        service = self.service
        service._outbox_stop.clear()
        service._extraction_retry._stop.clear()
        if service._extraction_discovery is not None:
            service._extraction_retry.start_discovery(service._extraction_discovery)
        if service._cfg.tool_result_externalization_enabled:
            service._initialize_tool_result_externalization(service._configured_tool_result_store)
        if getattr(service._cfg, 'shared_spaces_enabled', False):
            service._start_space_worker()
        if service._cfg.skill_sedimentation_enabled:
            service._start_skill_sedimentation_worker()
        service.start_extraction_recovery()
        if self.restart_code_sync:
            service._get_code_workspace_sync_service().start()
            self.restart_code_sync = False
        if self.restart_scene:
            service._ensure_scene_runtime()
            service._scene_manager.start()
            self.restart_scene = False
        if self.restart_outbox:
            service._start_outbox_worker()
        self.restart_outbox = False
