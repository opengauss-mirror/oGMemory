"""Forward participant callbacks to the service that owns the resources."""
import time


class ServiceLifecycle:
    def __init__(self, service, *, timeout=30):
        self.service = service
        self.timeout = timeout

    def pause(self):
        return self.service._pause_for_migration(time.monotonic() + self.timeout)

    def refresh(self):
        return self.service._refresh_after_migration()

    def resume(self):
        return self.service._resume_after_migration()
