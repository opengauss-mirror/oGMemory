#!/usr/bin/env python3
# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Standalone IndexService runner.

Starts the OutboxScheduler as a long-running process that periodically
scans the configured SQL or AGFS outbox events and processes their projections.

Usage:
    python scripts/run_index_service.py                    # uses config.yaml or env vars
    OGMEM_CONFIG=/path/to/config.yaml python scripts/run_index_service.py
"""

import logging
import os
import signal
import sys
import threading
import time
from concurrent.futures import Future

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    stream=sys.stderr,
)
from core.logging_config import configure_third_party_loggers
from core.operation_deadline import FutureWaitTimeout, wait_for_future

# APScheduler emits a start/finish pair for every interval job at INFO.  The
# index scheduler reports the useful outcome itself, so keep the framework's
# normal execution chatter out of the service log while preserving warnings
# and errors (missed/failed jobs).
logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)
logging.getLogger("apscheduler.scheduler").setLevel(logging.WARNING)
configure_third_party_loggers()
logger = logging.getLogger("index-service")


def _create_storage(cfg, *, invalidate_lexical_scopes=None):
    """Use the same storage backend as the API, not an unrelated AGFS outbox."""
    if cfg.storage_backend == "sql" or cfg.shared_spaces_enabled:
        from commit.sql_outbox_store import SQLOutboxStore
        from fs.sql_adapter import SQLContextFS
        from fs.sql_adapter.pool import SharedConnectionPool

        if not cfg.sql_connection_string:
            raise ValueError("SQL index service requires storage.connection_string")
        pool = SharedConnectionPool(
            cfg.sql_connection_string, pool_size=cfg.sql_pool_size,
            dialect=cfg.sql_dialect,
        )
        client = fs = None
        try:
            if cfg.storage_backend == "agfs":
                from fs.agfs_adapter.client import create_agfs_client
                from fs.agfs_adapter.space_bridge import AGFSSpaceBridge

                client = create_agfs_client(cfg)
                fs = AGFSSpaceBridge(pool, client, cfg.agfs_mount_prefix)
            else:
                fs = SQLContextFS(pool=pool)
            return fs, SQLOutboxStore(pool=pool, fs=fs), pool
        except BaseException:
            try:
                close = getattr(fs, 'close', None)
                if callable(close) and close() is False:
                    raise RuntimeError('shared content reader has not stopped')
            finally:
                try:
                    close = getattr(client, 'close', None)
                    if callable(close):
                        close()
                finally:
                    pool.close_all()
            raise

    from commit.outbox_store import OutboxStore
    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
    from fs.agfs_adapter.client import create_agfs_client

    client = create_agfs_client(cfg)
    try:
        fs = AGFSContextFS(client=client, mount_prefix=cfg.agfs_mount_prefix)
        return fs, OutboxStore(client=client, fs=fs, mount_prefix=cfg.agfs_mount_prefix,
                               invalidate_lexical_scopes=invalidate_lexical_scopes), None
    except BaseException:
        close = getattr(client, 'close', None)
        if callable(close):
            close()
        raise


def _build_service(cfg, admission):
    """Construct only index resources, while holding the process write permit."""
    from providers.config import ProviderConfig
    from service.index_service import IndexService

    closers = []
    def remember(obj, *, vector=False):
        release = getattr(obj, 'release_for_migration', None) if vector else None
        close = getattr(obj, 'close_all', None) or getattr(obj, 'close', None)
        if callable(release) or callable(close):
            closers.append((release, close))
        return obj
    def cleanup(*, for_migration=False):
        # Preserve a failed close for explicit lifecycle retry.
        while closers:
            release, close = closers[-1]
            action = (release or close) if for_migration else close
            if callable(action) and action() is False:
                raise RuntimeError("index resource has not finished closing")
            closers.pop()
    try:
        provider_cfg = ProviderConfig.from_ogmem_config(cfg)
        embedder = vector_index = None
        if not cfg.agfs_retrieval_enabled:
            embedder = remember(provider_cfg.create_embedder())
            vector_index = admission.guard(remember(provider_cfg.create_vector_index(), vector=True))
        from providers.composite_index import create_projection_writer
        projection = create_projection_writer(cfg, vector_index)
        if projection is not vector_index:
            remember(projection)
            admission.guard(projection.lexical_index)
            admission.guard(projection)
        lexical = getattr(projection, 'lexical_index', None)
        fs, outbox_store, storage_pool = _create_storage(
            cfg, invalidate_lexical_scopes=lexical.mark_scopes_dirty if lexical is not None else None)
        if storage_pool is not None:
            remember(storage_pool)
        else:
            admission.guard(remember(fs._client), mount_prefix=cfg.agfs_mount_prefix)
        if cfg.shared_spaces_enabled and cfg.storage_backend == 'agfs':
            remember(fs._stage_pool)
            admission.guard(remember(fs._agfs._client), mount_prefix=cfg.agfs_mount_prefix)
            remember(fs)
        fs = admission.guard(fs, mount_prefix=cfg.agfs_mount_prefix)
        outbox_store = admission.guard(outbox_store, mount_prefix=cfg.agfs_mount_prefix)
        llm = remember(provider_cfg.create_llm())
        usage_pool = storage_pool
        if cfg.sql_connection_string:
            from fs.sql_adapter.model_usage_store import SQLModelUsageStore
            from fs.sql_adapter.pool import SharedConnectionPool
            if usage_pool is None:
                usage_pool = remember(SharedConnectionPool(
                    cfg.sql_connection_string, pool_size=cfg.sql_pool_size, dialect=cfg.sql_dialect))
            usage_store = SQLModelUsageStore(usage_pool)
            for provider in (llm, embedder):
                tracker = getattr(provider, 'token_tracker', None)
                if tracker is not None:
                    tracker.set_usage_store(usage_store)
        service = IndexService(
            outbox_store=outbox_store, embedder=embedder, vector_index=projection,
            get_account_ids=lambda: [cfg.account_id], interval_seconds=cfg.index_interval,
            worker_count=cfg.index_workers, fs=fs, llm=llm,
            directory_summary_enabled=getattr(cfg, 'directory_summary_enabled', False),
            admission=admission)
        return service, cleanup
    except BaseException:
        cleanup()
        raise


class CoordinatedIndexRunner:
    """Register the official standalone producer in the instance migration gate."""
    def __init__(self, cfg, *, build_service=_build_service):
        from service.migration.maintenance import MaintenanceError
        from service.migration.executor import ExecutorStore, ServiceParticipant

        self.cfg, self.build_service = cfg, build_service
        self.service = self.cleanup = None
        self._cleanup_lock = threading.Lock()
        self._cleanup_result = None
        self.store = ExecutorStore.for_workspace(cfg.migration_workspace)
        self.participant = ServiceParticipant(self.store, pause=self.pause, refresh=self.refresh, resume=self.resume)
        self.admission = self.participant.admission
        try:
            self.participant.start_service()
        except BaseException:
            self.participant.close()
            raise

    def resume(self):
        if self.service is not None:
            return
        with self.admission.backend(write=True):
            self.service, self.cleanup = self.build_service(self.cfg, self.admission)
            try:
                self.service.start()
            except BaseException:
                self.pause(for_migration=False)
                raise

    def pause(self, *, for_migration=True, deadline=None):
        if self.service is not None:
            if deadline is None:
                self.service.stop(wait=True)
            else:
                self.service.stop(wait=True, deadline=deadline)
        if self.cleanup is not None:
            self._close_resources(for_migration, deadline)
        else:
            self.service = None
        return True

    def _close_resources(self, for_migration, deadline):
        from service.migration.maintenance import MaintenanceError

        with self._cleanup_lock:
            cleanup = self.cleanup
            if cleanup is None:
                return
            start = self._cleanup_result is None
            if start:
                self._cleanup_result = Future()
            result = self._cleanup_result

        def run():
            try:
                cleanup(for_migration=for_migration)
            except BaseException as exc:
                result.set_exception(exc)
            else:
                result.set_result(None)

        if start and deadline is None:
            run()
        elif start:
            try:
                threading.Thread(target=run, name='index-resource-close', daemon=True).start()
            except BaseException as exc:
                result.set_exception(exc)
        try:
            wait_for_future(result, deadline=deadline, block_without_deadline=False)
        except FutureWaitTimeout as exc:
            raise MaintenanceError('index resources have not closed') from exc
        except BaseException:
            with self._cleanup_lock:
                if self._cleanup_result is result:
                    self._cleanup_result = None
            raise
        else:
            with self._cleanup_lock:
                if self._cleanup_result is result:
                    self.service = self.cleanup = self._cleanup_result = None

    def refresh(self):
        # pause already discarded all process-local index/storage clients.
        if self.service is not None:
            raise RuntimeError('index service must stop before refresh')

    def get_aggregated_stats(self):
        service = self.service
        return service.get_aggregated_stats() if service is not None else {}

    def close(self, timeout=30):
        self.participant.shutdown(lambda deadline: self.pause(for_migration=False, deadline=deadline), timeout)


def main():
    from providers.unified_config import get_config
    cfg = get_config()
    service = CoordinatedIndexRunner(cfg)
    logger.info("Params: account=%s, interval=%ds, workers=%d",
                cfg.account_id, cfg.index_interval, cfg.index_workers)

    def shutdown(signum, frame):
        logger.info("Received signal %d, stopping...", signum)
        service.close()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    logger.info("IndexService running (Ctrl+C to stop)")

    last_stats = None
    while True:
        time.sleep(60)
        stats = service.get_aggregated_stats()
        if last_stats is not None and stats != last_stats:
            # Report only meaningful changes at INFO (new work, failures, or
            # worker lifecycle changes).  The full idle heartbeat remains
            # available at DEBUG for troubleshooting.
            logger.info("IndexService stats changed: %s", stats)
        else:
            logger.debug("IndexService heartbeat: %s", stats)
        last_stats = stats


if __name__ == "__main__":
    main()
