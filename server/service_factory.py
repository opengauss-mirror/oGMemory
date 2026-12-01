"""Register server processes before initializing business storage or workers."""
from service.migration.maintenance import MaintenanceError
from service.migration.executor import ExecutorStore, ServiceParticipant


def create_service(config, *, service_factory=None):
    from server.memory_service import MemoryService
    from server.migration_lifecycle import ServiceLifecycle

    gate = ExecutorStore.for_workspace(config.migration_workspace)
    lifecycle = None
    participant = ServiceParticipant(
        gate, pause=lambda: lifecycle.pause(), refresh=lambda: lifecycle.refresh(),
        resume=lambda: lifecycle.resume(),
    )
    try:
        service = (service_factory or MemoryService)(
            config=config, admission=participant.admission, defer_start=True,
        )
        lifecycle = ServiceLifecycle(service)
        service._migration_participant = participant
        service._migration_workspace = gate.workspace
        # Construction is inert. Startup acquires admission atomically against
        # entering maintenance, including the first request in a new process.
        participant.start_service()
        return service
    except BaseException:
        # Keep any uncertain operation registered; a failed constructor must
        # not make it disappear from a later migration drain.
        participant.close()
        raise


def close_service(service, *, timeout=30):
    """Stop workers before retiring the process registration and OS lease."""
    import time

    participant = getattr(service, '_migration_participant', None)
    if participant is None:
        shutdown = getattr(service, 'shutdown', None)
        if callable(shutdown):
            shutdown()
        return
    def close_resources(deadline):
        participant.wait_for_other_operations(deadline)
        if service.shutdown(join_timeout=max(0, deadline - time.monotonic()), checkpoint_sessions=True) is False:
            raise MaintenanceError('business workers have not stopped')

    participant.shutdown(close_resources, timeout)
    service._migration_participant = None
