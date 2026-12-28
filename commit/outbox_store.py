"""Outbox event storage for async index synchronization.

Persists OutboxEvents to AGFS for processing by OutboxWorker.
"""

import hashlib
import json
import re
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import NamedTuple, TypeGuard

from pyagfs import AGFSClient
from pyagfs.exceptions import AGFSClientError

from core.agfs_layout import LEXICAL_OUTBOX_DIR
from commit.code_resource_events import (
    build_code_resource_delete_event,
    build_code_resource_write_event,
)
from commit.outbox_scope import record_persisted_event, remember_persisted_event
from core.enums import EventType
from core.errors import ConcurrentModificationError
from core.interfaces import ContextFS, MemoryProjectionFS, MemoryProjectionLease
from core.lexical import lexical_scopes_from_index_records
from core.logging_config import get_logger
from core.models import ContextNode, IndexRecord, OutboxEvent, RequestContext

logger = get_logger(__name__)
_AGENT_PROCESSING_LEASE = ContextVar("agent_processing_lease", default=None)
_PROCESSING_LEASES = ContextVar("outbox_processing_leases", default=None)
_CANCEL_PREFIX = ".cancel-"
_PREPARED_MEMORY = re.compile(r"\.prepare-([a-f0-9-]{36})\.json")


class _ProcessingLease:
    """Expose only the processing owner's staging area and ownership check."""

    def __init__(self, resource):
        self._resource = resource

    @property
    def lock_path(self) -> str:
        return self._resource.lock_path

    @property
    def outbox_directory(self) -> str:
        return f"{self.lock_path}/outbox-{self._resource.owner_token}"

    def ensure_owned(self) -> None:
        self._resource.ensure_owned()


class _LexicalPreparation(NamedTuple):
    uri: str
    event_id: str
    event_type: str


def _legacy_lexical_marker(data: dict) -> _LexicalPreparation | OutboxEvent:
    """Only pre-.cancel writers stored both record types under .prepare."""
    if data.keys() == set(_LexicalPreparation._fields):
        return _LexicalPreparation(**data)
    return OutboxEvent(**data)


def supports_memory_projection(fs: object) -> TypeGuard[MemoryProjectionFS]:
    """Require class-defined methods. Dynamic attributes can satisfy instance protocol checks."""
    return issubclass(type(fs), MemoryProjectionFS)


def prepared_memory_name(event_id: str) -> str:
    return f".prepare-{event_id}.json"


def _cancel_marker_name(event_id: str) -> str:
    return f"{_CANCEL_PREFIX}{event_id}.json"


class OutboxPublishOutcomeUnknownError(RuntimeError):
    """Raised when an atomic event publish cannot be classified safely."""


def serialize_outbox_event(event: OutboxEvent) -> bytes:
    """Return the canonical on-disk representation of an Outbox event."""

    return json.dumps(
        {
            "event_id": event.event_id,
            "event_type": event.event_type,
            "uri": event.uri,
            "payload": event.payload,
            "status": event.status,
            "retry_count": event.retry_count,
            "created_at": event.created_at,
            "next_retry_at": event.next_retry_at,
        },
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")


class OutboxStore:
    """Persists OutboxEvents to AGFS .outbox/ directories.

    OutboxEvents are written alongside the node directory:
    /{mount_prefix}/accounts/{...}/node/.outbox/{event_id}.json

    These are processed by OutboxWorker (index package) to sync
    changes to the vector index.
    """

    migration_runtime_writes = frozenset({
        'build_write_event', 'cancel_pending_upserts', 'claim_agent_event',
        'claim_processing_event', 'defer', 'ensure_processing_owned', 'increment_retry',
        'mark_done', 'mark_processing', 'move_to_dlq', 'persist_event',
        'prepare_lexical_projection', 'processing_lock', 'projection_is_quiescent',
        'register_archive', 'register_delete', 'register_directory', 'register_once',
        'register_relation', 'register_write', 'release', 'save_payload', 'try_acquire'
    })

    migration_read_methods = frozenset({
        'count_unfinished', 'get_event_status', 'is_event_current', 'list_pending',
        'list_pending_events'
    })

    _DELETE_TOMBSTONE_NAME = ".delete_tombstone.json"
    _DELETE_TOMBSTONE_PENDING = "PENDING"
    _DELETE_TOMBSTONE_ACKNOWLEDGING = "ACKNOWLEDGING"
    _NODE_PAYLOAD_NAMES = (
        "content.md",
        ".relations.json",
        ".abstract.md",
        ".overview.md",
        ".meta.json",
    )

    def __init__(self, client: AGFSClient, fs: ContextFS, mount_prefix: str = "/local", *,
                 invalidate_lexical_scopes=None):
        """Initialize OutboxStore.

        Args:
            client: AGFS client for file operations
            fs: ContextFS for URI to path conversion (must be AGFSContextFS)
            mount_prefix: AGFS mount point prefix (default: "/local")
                         Must match the mount_prefix used by AGFSContextFS
            invalidate_lexical_scopes: Enable durable lexical tracking and invalidate failed scopes before queue cleanup.

        Raises:
            ValueError: If mount_prefix contains path traversal patterns
        """
        # Security: validate mount_prefix to prevent path traversal attacks
        if ".." in mount_prefix or not mount_prefix.startswith("/"):
            raise ValueError(f"Invalid mount_prefix: must be absolute path without '..': {mount_prefix}")

        self._client = client
        self._fs = fs
        self._mount_prefix = mount_prefix.rstrip("/")
        self._invalidate_lexical_scopes = invalidate_lexical_scopes
        self._prepared_lexical_accounts: set[str] = set()

    def _lexical_queue(self, account_id: str) -> str:
        self._validate_account_id(account_id)
        return f"{self._mount_prefix}/accounts/{account_id}/{LEXICAL_OUTBOX_DIR}"

    def _lexical_queue_entries(self, account_id: str) -> set[str]:
        try:
            return {entry["name"] for entry in self._client.ls(self._lexical_queue(account_id))
                    if re.fullmatch(r"[a-f0-9-]+\.json", entry["name"].removeprefix(_CANCEL_PREFIX))
                    or _PREPARED_MEMORY.fullmatch(entry["name"])}
        except Exception as exc:
            if self._is_not_found_error(exc):
                return set()
            raise

    def projection_is_quiescent(self, *, account_id: str) -> bool | None:
        if account_id not in self._prepared_lexical_accounts:
            return None
        return not self._lexical_queue_entries(account_id)

    def prepare_lexical_projection(self, *, account_id: str) -> bool:
        # Certify legacy node-local events once, outside the retrieval request.
        if account_id in self._prepared_lexical_accounts:
            return True
        if self.count_unfinished(account_id, event_type=EventType.UPSERT_CONTEXT.value)["total"]:
            return False
        self._prepared_lexical_accounts.add(account_id)
        return True

    def _reconcile_lexical_queue(self, account_id: str, listed_events: set[str]) -> None:
        entries = self._lexical_queue_entries(account_id)
        queue = self._lexical_queue(account_id)
        for name in entries - listed_events:
            path = f"{queue}/{name}"
            try:
                raw = self._client.read(path)
            except Exception as exc:
                if self._is_not_found_error(exc):
                    continue
                raise
            data = self._load_event_json(raw)
            uri, event_id = data["uri"], data["event_id"]
            cancelling = name == _cancel_marker_name(event_id)
            marker = cancelling or name == prepared_memory_name(event_id)
            if ((not marker and name != event_id + ".json") or not uri.startswith(f"ctx://{account_id}/")
                    or data.get("event_type") != EventType.UPSERT_CONTEXT.value):
                raise ValueError("lexical pending event identity differs from its path")
            # Markers block readiness. Only interrupted cancellation can restore
            # tracking for work that remains live in the node Outbox.
            if marker:
                try:
                    with self.processing_lock(uri):
                        if self._has_preparation(uri, event_id):
                            continue
                        status = self.get_event_status(uri, event_id)
                        if status in {None, "DONE"} or self._file_present(f"{queue}/{event_id}.json"):
                            self._rm_if_present(path)
                        elif self._file_present(path) and (
                            cancelling or isinstance(_legacy_lexical_marker(data), OutboxEvent)
                        ):
                            # Cancellation stopped before deleting the live event.
                            # Restore its lexical tracking, including DLQ processing.
                            self._client.mv(path, f"{queue}/{event_id}.json")
                except (ConcurrentModificationError, TimeoutError):
                    pass
                continue
            status = self.get_event_status(uri, event_id)
            if status == "FAILED":
                records = [IndexRecord(**record) for record in data["payload"]["records"]]
                scopes = lexical_scopes_from_index_records(records)
                if records and (not scopes or any(account != account_id for account, _ in scopes)):
                    raise ValueError("failed lexical event must identify its account and owner scopes")
                if scopes:
                    self._invalidate_lexical_scopes(scopes)
            if status in {"DONE", "FAILED"}:
                self._rm_if_present(path)
            elif status is None:
                try:
                    with self.processing_lock(uri):
                        if self.get_event_status(uri, event_id) is not None or self._has_preparation(uri, event_id):
                            continue
                        # A cancellation or supersession may have retired the entry
                        # between the account listing and acquiring this lease.
                        if self._file_present(path):
                            self._publish_event_file(
                                self._uri_to_agfs_path(uri) + ".outbox", event_id, raw, node_uri=uri,
                            )
                except (ConcurrentModificationError, TimeoutError):
                    continue

    def _node_lexical_queue(self, uri: str) -> str:
        return self._lexical_queue(uri.removeprefix("ctx://").split("/", 1)[0])

    def _remove_lexical_entry(self, uri: str, name: str) -> None:
        # A previous writer may have tracked this event under a different configuration.
        self._rm_if_present(f"{self._node_lexical_queue(uri)}/{name}")

    def _finish_lexical_pending(self, node_uri: str, event_id: str) -> None:
        try:
            self._remove_lexical_entry(node_uri, event_id + ".json")
            self._remove_lexical_entry(node_uri, prepared_memory_name(event_id))
            self._remove_lexical_entry(node_uri, _cancel_marker_name(event_id))
        except Exception:
            logger.warning("Could not remove lexical pending event %s", event_id, exc_info=True)

    def _processing_key(self, node_uri: str):
        return (self._client.api_base, self._uri_to_agfs_path(node_uri).rstrip("/"))

    @contextmanager
    def processing_lock(self, node_uri: str, *, timeout_seconds: float = 0) -> Iterator[_ProcessingLease]:
        """Hold a renewable cross-process lease for one URI's projection."""
        from fs.agfs_adapter.agfs_context_fs import AGFSContextFS, parse_uri

        key = self._processing_key(node_uri)
        leases = _PROCESSING_LEASES.get() or {}
        if key in leases:
            lease = leases[key]
            lease.ensure_owned()
            yield lease
            lease.ensure_owned()
            return
        account_id = parse_uri(node_uri)["account"]
        lock_id = hashlib.sha256(key[1].encode("utf-8")).hexdigest()
        lock_uri = f"ctx://{account_id}/resources/outbox-processing-{lock_id}"
        ctx = RequestContext(account_id=account_id, user_id="outbox-worker",
                             agent_id="outbox-worker", session_id=lock_id, trace_id=lock_id)
        fs = AGFSContextFS(self._client, mount_prefix=self._mount_prefix)
        with fs.resource_mutation_lock(lock_uri, ctx, timeout_seconds=timeout_seconds) as resource:
            lease = _ProcessingLease(resource)
            self._client.mkdir(lease.outbox_directory)
            lease.ensure_owned()
            token = _PROCESSING_LEASES.set({**leases, key: lease})
            try:
                yield lease
            finally:
                _PROCESSING_LEASES.reset(token)

    def _stage_leased_file(self, lease: MemoryProjectionLease, data: bytes) -> str:
        """Takeover removes this owner's rename source even after the final check."""
        lease.ensure_owned()
        temporary = f"{lease.outbox_directory}/.outbox-{uuid.uuid4().hex}.json"
        try:
            self._client.write(temporary, data)
            lease.ensure_owned()
        except Exception:
            self._cleanup_failed_staging(temporary)
            raise
        return temporary

    def _cleanup_failed_staging(self, temporary: str) -> None:
        try:
            self._rm_if_present(temporary)
        except Exception:
            logger.warning("Failed to clean up staged outbox file %s", temporary, exc_info=True)

    def ensure_processing_owned(self, event: OutboxEvent, node_uri: str) -> None:
        self._check_agent_lease(event)
        lease = getattr(event, "_outbox_processing_lease", None)
        if lease is not None:
            lease.ensure_owned()
            if (_PROCESSING_LEASES.get() or {}).get(self._processing_key(node_uri)) is not lease:
                raise RuntimeError("Outbox processing lease scope changed")
        source_lease = getattr(event, "_outbox_archive_source_lease", None)
        if source_lease is not None:
            source_lease.ensure_owned()

    @contextmanager
    def claim_processing_event(self, event: OutboxEvent, node_uri: str, worker_id: str):
        """Reload and claim a live event, retaining its lease through acknowledgement."""
        with self.processing_lock(node_uri) as lease:
            path = self._uri_to_agfs_path(node_uri) + ".outbox/" + event.event_id + ".json"
            try:
                data = self._load_event_json(self._client.read(path))
            except Exception as exc:
                if self._is_not_found_error(exc):
                    yield False
                    return
                raise
            if data.get("event_id") != event.event_id or data.get("uri") != node_uri:
                raise ValueError("Outbox event identity changed during claim")
            if data.get("status", "PENDING") not in {"PENDING", "PROCESSING"}:
                yield False
                return
            next_retry_at = data.get("next_retry_at", "")
            if next_retry_at and datetime.now(UTC) < datetime.fromisoformat(next_retry_at):
                yield False
                return
            event.event_type = data["event_type"]
            event.payload, event.retry_count = data.get("payload", {}), data.get("retry_count", 0)
            event.status, event.next_retry_at = data.get("status", "PENDING"), next_retry_at
            event._outbox_processing_lease = lease
            with ExitStack() as locks:
                if event.event_type == EventType.ARCHIVE_CONTEXT.value and "dreaming_archive_source" in event.payload:
                    from fs.agfs_adapter.dreaming import archive_source_uri

                    event._outbox_archive_source_lease = locks.enter_context(
                        self.processing_lock(archive_source_uri(event))
                    )
                elif event.event_type == EventType.ARCHIVE_CONTEXT.value and "canonical_archive_source" in event.payload:
                    from fs.agfs_adapter.archive_receipts import archive_source_uri

                    event._outbox_archive_source_lease = locks.enter_context(
                        self.processing_lock(archive_source_uri(event))
                    )
                yield self.try_acquire(event, node_uri, worker_id)

    def _write_processing_file(
        self, path: str, data: bytes, event: OutboxEvent, node_uri: str, *, replace_existing: bool = False,
    ) -> None:
        self.ensure_processing_owned(event, node_uri)
        lease = getattr(event, "_outbox_processing_lease", None)
        if lease is None:
            self._client.write(path, data)
            return
        temporary = f"{lease.outbox_directory}/.outbox-{uuid.uuid4().hex}.json"
        try:
            self._client.write(temporary, data)
            self.ensure_processing_owned(event, node_uri)
            try:
                self._client.mv(temporary, path)
            except AGFSClientError as exc:
                if not replace_existing or not str(exc).lower().startswith("file already exists:"):
                    raise
                # SQLFS atomically replaces file data on write, but rejects rename over an existing path.
                self.ensure_processing_owned(event, node_uri)
                self._client.write(path, data)
            self.ensure_processing_owned(event, node_uri)
        finally:
            self._rm_if_present(temporary)

    def _remove_processing_file(self, path: str, event: OutboxEvent, node_uri: str) -> bool:
        """Acknowledge by moving a file into the current owner's private directory."""
        self.ensure_processing_owned(event, node_uri)
        lease = getattr(event, "_outbox_processing_lease", None)
        if lease is None:
            return self._rm_if_present(path)
        completed = f"{lease.outbox_directory}/.completed-{uuid.uuid4().hex}"
        try:
            self._client.mv(path, completed)
        except Exception as exc:
            self.ensure_processing_owned(event, node_uri)
            if self._is_not_found_error(exc):
                return False
            raise
        self._rm_if_present(completed)
        return True

    def _projection_storage(self) -> MemoryProjectionFS:
        if not supports_memory_projection(self._fs):
            raise TypeError("memory recovery requires a projection-aware storage adapter")
        return self._fs

    def publish_memory(self, node: ContextNode, ctx: RequestContext, event: OutboxEvent) -> bool:
        """Hold the URI lease across preparation, commit and idempotent registration."""
        fs = self._projection_storage()
        fs.validate_memory_projection(node, ctx, event)
        self._check_agent_lease()
        with self.processing_lock(node.uri, timeout_seconds=5) as lease:
            if self._invalidate_lexical_scopes is not None:
                # Account readiness must be fenced before the metadata commit,
                # including when registration never reaches the lexical queue.
                reference = _LexicalPreparation(node.uri, event.event_id, event.event_type)
                self._publish_event_file(
                    self._lexical_queue(ctx.account_id), prepared_memory_name(event.event_id).removesuffix(".json"),
                    json.dumps(reference._asdict()).encode(), node_uri=node.uri,
                )
            fs.write_memory_with_projection(node, ctx, event, lease=lease)
            try:
                self.register_once(event, ctx)
            except Exception:
                logger.warning("Memory committed with pending projection %s", event.event_id, exc_info=True)
                return False
            try:
                self._retire_preparation(event.uri, event.event_id)
            except Exception:
                logger.warning("Could not retire prepared projection %s", event.event_id, exc_info=True)
            return True

    def _has_preparation(self, uri: str, event_id: str) -> bool:
        return self._file_present(self._uri_to_agfs_path(uri) + ".outbox/" + prepared_memory_name(event_id))

    def _file_present(self, path: str) -> bool:
        try:
            self._client.stat(path)
            return True
        except Exception as exc:
            if self._is_not_found_error(exc):
                return False
            raise

    def _retire_preparation(self, uri: str, event_id: str) -> None:
        name = prepared_memory_name(event_id)
        self._rm_if_present(self._uri_to_agfs_path(uri) + ".outbox/" + name)
        self._remove_lexical_entry(uri, name)

    def _discard_preparation(self, uri: str, event_id: str) -> None:
        """Under the URI lease, remove the replay source before retiring its preparation."""
        self._remove_lexical_entry(uri, event_id + ".json")
        self._retire_preparation(uri, event_id)

    def _prepared_memory(self, directory: str, name: str) -> OutboxEvent:
        event = OutboxEvent(**self._load_event_json(self._client.read(f"{directory}/{name}")))
        if (event.event_type != EventType.UPSERT_CONTEXT.value
                or name != prepared_memory_name(event.event_id)
                or self._uri_to_agfs_path(event.uri) + ".outbox" != directory):
            raise ValueError("prepared memory event identity differs from its path")
        return event

    def _recover_memory(self, directory: str, name: str) -> str | None:
        """Recheck under the writer's lease so cancellation and DONE win."""
        event = self._prepared_memory(directory, name)
        with self.processing_lock(event.uri) as lease:
            if not self._has_preparation(event.uri, event.event_id):
                return None
            published = False
            if self._projection_storage().settle_memory_projection(event, lease=lease):
                published = self._register_once_locked(event, preparation=name)
            elif self.get_event_status(event.uri, event.event_id) is None:
                lease.ensure_owned()
                self._discard_preparation(event.uri, event.event_id)
                return None
            lease.ensure_owned()
            self._retire_preparation(event.uri, event.event_id)
            return event.event_id + ".json" if published else None

    def _try_recover_memory(self, directory: str, name: str) -> str | None:
        if not _PREPARED_MEMORY.fullmatch(name):
            return None
        try:
            return self._recover_memory(directory, name)
        except (ConcurrentModificationError, TimeoutError):
            return None
        except Exception as exc:
            if not self._is_not_found_error(exc):
                logger.warning("Could not recover %s", name, exc_info=True)
            return None

    def register_write(
        self,
        node: ContextNode,
        ctx: RequestContext
    ) -> OutboxEvent:
        """Register a node write for index synchronization.

        Called after successful ContextFS.write_node().

        Args:
            node: ContextNode that was written
            ctx: RequestContext for this operation

        Returns:
            OutboxEvent that was registered
        """
        self._check_agent_lease()
        event = self.build_write_event(node)
        self.persist_event(event, node.uri)
        return event

    def build_write_event(self, node: ContextNode) -> OutboxEvent:
        """Build a self-contained UPSERT event without persisting it."""
        return build_code_resource_write_event(node)

    def register_delete(
        self,
        uri: str,
        ctx: RequestContext
    ) -> OutboxEvent:
        """Register a node deletion for index synchronization.

        Args:
            uri: URI of deleted node
            ctx: RequestContext for this operation

        Returns:
            OutboxEvent that was registered
        """
        event = self.build_delete_event(uri)
        self.persist_event(event, uri)
        return event

    @staticmethod
    def build_delete_event(uri: str) -> OutboxEvent:
        """Build a DELETE event containing every canonical record id."""
        return build_code_resource_delete_event(uri)

    def persist_event(
        self,
        event: OutboxEvent,
        node_uri: str | None = None,
    ) -> OutboxEvent:
        """Persist a pre-built event at its owning node Outbox."""

        self._write_event(event, node_uri or event.uri)
        return event

    def _register_once_locked(self, event: OutboxEvent, *, preparation: str | None = None) -> bool:
        """Publish only if the URI lease protects an event with no prior outcome."""
        if self.get_event_status(event.uri, event.event_id) is not None:
            return False
        if preparation and self._invalidate_lexical_scopes is None:
            # Preserve the original writer's readiness tracking until acknowledgement.
            self._publish_lexical_event(event.uri, event, preparation=preparation)
        self.persist_event(event)
        return True

    def register_once(self, event: OutboxEvent, ctx: RequestContext) -> None:
        if event.event_type != EventType.EXTRACT_AGENT_MEMORY.value:
            with self.processing_lock(event.uri, timeout_seconds=5):
                self._register_once_locked(event)
            return
        with self._agent_event_lock(event):
            node_path = self._uri_to_agfs_path(event.uri)
            if self._cleanup_completed_agent_event(event):
                return
            if not self.is_event_current(event.event_id, event.uri):
                current = ""
                for part in node_path.strip("/").split("/"):
                    current += "/" + part
                    try:
                        self._client.mkdir(current)
                    except Exception as exc:
                        if "exists" not in str(exc).lower():
                            raise
                self.persist_event(event)

    def save_payload(self, event: OutboxEvent) -> None:
        if event.event_type == EventType.DREAM_MEMORY.value and getattr(event, "_outbox_processing_lease", None):
            path = self._uri_to_agfs_path(event.uri) + ".outbox/" + event.event_id + ".json"
            self._write_processing_file(path, serialize_outbox_event(event), event, event.uri, replace_existing=True)
            return
        if event.event_type != EventType.EXTRACT_AGENT_MEMORY.value:
            self.ensure_processing_owned(event, event.uri)
            self.persist_event(event)
            return
        with self._agent_event_lock(event):
            self._check_agent_lease(event)
            if not self._cleanup_completed_agent_event(event):
                self.persist_event(event)

    def _agent_event_done(self, event: OutboxEvent) -> bool:
        try:
            self._client.read(self._uri_to_agfs_path(event.uri) + ".agent_memory_done")
            return True
        except Exception as exc:
            if not self._is_not_found_error(exc):
                raise
            return False

    def _agent_event_lock(self, event: OutboxEvent):
        from fs.agfs_adapter.agfs_context_fs import AGFSContextFS

        ctx = RequestContext(**event.payload["context"])
        fs = AGFSContextFS(self._client, mount_prefix=self._mount_prefix)
        return fs.resource_mutation_lock(event.uri, ctx)

    def _remove_agent_event_files(self, event: OutboxEvent) -> None:
        prefix = self._uri_to_agfs_path(event.uri) + ".outbox/" + event.event_id
        self._rm_if_present(prefix + ".processing")
        self._rm_if_present(prefix + ".json")

    def _cleanup_completed_agent_event(self, event: OutboxEvent) -> bool:
        """Finish acknowledged cleanup while holding the event mutation lock."""
        if not self._agent_event_done(event):
            return False
        self._remove_agent_event_files(event)
        return True

    @staticmethod
    def _check_agent_lease(event=None):
        current = _AGENT_PROCESSING_LEASE.get()
        if current is not None and (event is None or current[0] == event.uri):
            current[1].ensure_owned()

    @contextmanager
    def claim_agent_event(self, event: OutboxEvent, worker_id: str):
        """Hold a renewable lease from claim through checkpoint and acknowledgement."""
        from fs.agfs_adapter.agfs_context_fs import AGFSContextFS

        ctx = RequestContext(**event.payload["context"])
        fs = AGFSContextFS(self._client, mount_prefix=self._mount_prefix)
        with ExitStack() as stack:
            try:
                lease = stack.enter_context(fs.resource_mutation_lock(
                    event.uri + "-worker", ctx, timeout_seconds=0))
            except TimeoutError:
                yield False
                return
            with self._agent_event_lock(event):
                pending = []
                path = self._uri_to_agfs_path(event.uri) + ".outbox/"
                if not self._cleanup_completed_agent_event(event):
                    self._collect_outbox_events(path, [{"name": event.event_id + ".json"}], pending)
                acquired = bool(pending)
                if acquired:
                    fresh = pending[0][1]
                    event.payload, event.retry_count = fresh.payload, fresh.retry_count
                    event.status, event.next_retry_at = fresh.status, fresh.next_retry_at
                    acquired = self._try_acquire(event, event.uri, worker_id)
            token = _AGENT_PROCESSING_LEASE.set((event.uri, lease))
            try:
                yield acquired
            finally:
                _AGENT_PROCESSING_LEASE.reset(token)

    def register_archive(
        self,
        uri: str,
        ctx: RequestContext,
        *,
        record_ids: list[str] | None = None,
    ) -> OutboxEvent:
        """Register a node archive for index synchronization.

        Args:
            uri: URI of archived node
            ctx: RequestContext for this operation

        Returns:
            OutboxEvent that was registered
        """
        event_id = str(uuid.uuid4())
        event = OutboxEvent(
            event_id=event_id,
            event_type=EventType.ARCHIVE_CONTEXT.value,
            uri=uri,
            payload={"ids_to_delete": record_ids} if record_ids is not None else {},
            status="PENDING",
        )

        self._write_event(event, uri)
        return event

    def register_relation(
        self,
        edges: list,
        ctx: RequestContext
    ) -> OutboxEvent:
        """Register relation edge updates for index synchronization.

        Args:
            edges: List of RelationEdge objects
            ctx: RequestContext for this operation

        Returns:
            OutboxEvent that was registered
        """
        # Use the first edge's URI as the base location
        base_uri = edges[0].from_uri if edges else ""

        event_id = str(uuid.uuid4())
        event = OutboxEvent(
            event_id=event_id,
            event_type=EventType.UPSERT_RELATION.value,
            uri=base_uri,
            payload={
                "edges": [
                    {
                        "from_uri": e.from_uri,
                        "to_uri": e.to_uri,
                        "relation_type": e.relation_type,
                        "weight": e.weight,
                    }
                    for e in edges
                ],
            },
            status="PENDING",
        )

        if base_uri:
            self._write_event(event, base_uri)

        return event

    def register_directory(
        self,
        node: ContextNode,
        ctx: RequestContext
    ) -> OutboxEvent:
        """Register UPSERT_DIRECTORY event for node's parent directory.

        Collects sibling abstracts (max 20) and writes OutboxEvent
        with payload self-contained — indexer does NOT access AGFS.

        Args:
            node: ContextNode that was written (child of the directory)
            ctx: RequestContext for this operation

        Returns:
            OutboxEvent that was registered
        """
        dir_uri = self._node_uri_to_directory_uri(node.uri)
        abstracts = self._collect_sibling_abstracts(node.uri, ctx)

        payload = {
            "directory_uri": dir_uri,
            "child_abstracts": abstracts,
            "filters": {
                "account_id": ctx.account_id,
                "owner_space": node.owner_space,
            },
        }

        event_id = str(uuid.uuid4())
        event = OutboxEvent(
            event_id=event_id,
            event_type=EventType.UPSERT_DIRECTORY.value,
            uri=dir_uri,
            payload=payload,
            status="PENDING",
        )

        # Directory URIs (e.g. ctx://acct/users/u1/memories/cat/) lack a slug,
        # so uri_to_path() won't match. Build AGFS path directly.
        dir_agfs_path = (self._mount_prefix or "") + "/accounts/" + dir_uri.replace("ctx://", "").rstrip("/")
        outbox_path = f"{dir_agfs_path}/.outbox/{event.event_id}.json"

        # Ensure .outbox directory exists
        try:
            self._client.mkdir(f"{dir_agfs_path}/.outbox")
        except Exception:
            pass

        # Serialize and write event
        event_json = json.dumps({
            "event_id": event.event_id,
            "event_type": event.event_type,
            "uri": event.uri,
            "payload": event.payload,
            "status": event.status,
            "retry_count": event.retry_count,
            "created_at": event.created_at,
        }, ensure_ascii=False, indent=2)

        self._client.write(outbox_path, event_json.encode('utf-8'))
        record_persisted_event(dir_uri, event.event_id)

        return event

    def _node_uri_to_directory_uri(self, node_uri: str) -> str:
        """Convert leaf node URI to parent directory URI.

        Args:
            node_uri: Full URI of a leaf node

        Returns:
            Parent directory URI with trailing slash

        Example:
            ctx://acme/users/u1/memories/preferences/coffee
            → ctx://acme/users/u1/memories/preferences/
        """
        # Remove trailing slash and final slug, add trailing slash
        parts = node_uri.rstrip("/").rsplit("/", 1)
        return parts[0] + "/"

    def _collect_sibling_abstracts(
        self,
        node_uri: str,
        ctx: RequestContext
    ) -> list[str]:
        """Collect sibling node abstracts from AGFS.

        Args:
            node_uri: URI of a node in the directory
            ctx: RequestContext for access control

        Returns:
            List of abstract strings (max 20)
        """
        dir_uri = self._node_uri_to_directory_uri(node_uri)
        try:
            siblings = self._fs.list_children(dir_uri, ctx)
        except Exception:
            return []

        abstracts = []
        for sibling_uri in siblings[:20]:
            try:
                node = self._fs.read_node(sibling_uri, ctx)
                if node and node.abstract:
                    abstracts.append(node.abstract[:200])
            except Exception:
                continue
        return abstracts

    def _uri_to_agfs_path(self, uri: str) -> str:
        """Convert ContextEngine URI to AGFS path with mount prefix.

        Handles both node URIs (ctx://acct/users/u1/memories/cat/slug)
        and directory URIs (ctx://acct/users/u1/memories/cat/).
        """
        from fs.agfs_adapter.agfs_context_fs import uri_to_path

        try:
            base_path = uri_to_path(uri)
        except ValueError:
            # Directory-level URI (no slug) — build path directly
            base_path = "/accounts/" + uri.replace("ctx://", "").rstrip("/") + "/"

        if self._mount_prefix:
            return self._mount_prefix + base_path
        return base_path

    @remember_persisted_event
    def _write_event(self, event: OutboxEvent, node_uri: str) -> None:
        """Write OutboxEvent to .outbox/ directory using atomic write pattern.

        Uses write-to-temp + rename for atomicity:
        1. Stage under the current URI lease, or locally for unleased writes
        2. Rename to {event_id}.json (atomic operation)

        Args:
            event: OutboxEvent to write
            node_uri: URI of the associated node (for path calculation)

        Raises:
            ValueError: If node_uri contains path traversal patterns
        """
        # SECURITY: Validate URI format and reject path traversal
        from fs.agfs_adapter.agfs_context_fs import parse_uri
        try:
            components = parse_uri(node_uri)
        except ValueError as e:
            raise ValueError(f"Invalid node_uri in OutboxEvent: {node_uri}") from e

        # Check each URI component for path traversal patterns
        for key, val in components.items():
            val_str = str(val)
            if ".." in val_str or val_str.startswith("/"):
                raise ValueError(
                    f"Path traversal detected in URI component '{key}': {val_str}"
                )

        # Get node path and construct outbox path (with mount_prefix)
        node_path = self._uri_to_agfs_path(node_uri)
        encoded = serialize_outbox_event(event)
        track = self._invalidate_lexical_scopes is not None and event.event_type == EventType.UPSERT_CONTEXT.value
        lock = self.processing_lock(node_uri, timeout_seconds=5) if track else nullcontext()
        with lock:
            if track:
                self._publish_lexical_event(node_uri, event, encoded=encoded)
            self._publish_event_file(node_path + ".outbox", event.event_id, encoded, node_uri=node_uri)

    def _publish_lexical_event(
        self, node_uri: str, event: OutboxEvent, *, encoded: bytes | None = None, preparation: str | None = None,
    ) -> None:
        """Publish under the URI lease, preserving an existing lexical handoff during recovery."""
        queue = self._node_lexical_queue(node_uri)
        if preparation is not None and (
            not self._file_present(f"{queue}/{preparation}") or self._file_present(f"{queue}/{event.event_id}.json")
        ):
            return
        self._publish_event_file(
            queue, event.event_id, encoded if encoded is not None else serialize_outbox_event(event), node_uri=node_uri,
        )

    def _ensure_outbox_directory(self, path: str) -> None:
        try:
            self._client.mkdir(path)
        except Exception:
            pass  # The following write distinguishes an existing directory from a failure.

    def _publish_event_file(self, outbox_dir: str, event_id: str, event_bytes: bytes, *, node_uri: str) -> None:
        leases = _PROCESSING_LEASES.get()
        lease = leases.get(self._processing_key(node_uri)) if leases else None
        self._ensure_outbox_directory(outbox_dir)
        event_path = f"{outbox_dir}/{event_id}.json"
        try:
            if lease is not None:
                temp_path = self._stage_leased_file(lease, event_bytes)
            else:
                temp_path = f"{outbox_dir}/.tmp_{event_id}.json"
                self._client.write(temp_path, event_bytes)
        except Exception as e:
            logger.error("Failed to stage outbox event %s: %s", event_id, e)
            raise

        # Move to the final path.  AGFS exposes same-backend atomic rename as
        # ``mv``; a direct final write would expose a partially written event.
        try:
            self._client.mv(temp_path, event_path)
        except Exception as exc:
            try:
                final_raw = self._client.read(event_path)
            except Exception as inspect_exc:
                if self._is_not_found_error(inspect_exc):
                    try:
                        self._client.rm(temp_path)
                    except Exception:
                        pass
                    raise exc
                try:
                    self._client.rm(temp_path)
                except Exception:
                    pass
                raise OutboxPublishOutcomeUnknownError(
                    "AGFS Outbox publish outcome cannot be proven"
                ) from inspect_exc

            if isinstance(final_raw, bytearray):
                final_raw = bytes(final_raw)
            elif isinstance(final_raw, str):
                final_raw = final_raw.encode("utf-8")
            if final_raw == event_bytes:
                try:
                    self._client.rm(temp_path)
                except Exception:
                    pass
                return
            try:
                self._client.rm(temp_path)
            except Exception:
                pass
            raise OutboxPublishOutcomeUnknownError(
                "AGFS Outbox publish outcome cannot be proven"
            ) from exc

    @staticmethod
    def _is_not_found_error(exc: Exception) -> bool:
        message = str(exc).lower()
        return any(marker in message for marker in ("no such file", "no such directory", "not found"))

    def _rm_if_present(self, path: str, *, recursive: bool = False) -> bool:
        try:
            if recursive:
                self._client.rm(path, recursive=True)
            else:
                self._client.rm(path)
            return True
        except Exception as exc:
            if self._is_not_found_error(exc):
                return False
            raise

    @staticmethod
    def _load_event_json(raw) -> dict:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        if not isinstance(raw, str):
            raise TypeError("Outbox event content must be bytes or text")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Outbox event content must be a JSON object")
        return data

    def cancel_pending_upserts(self, node_uri: str) -> list[str]:
        """Serialize cancellation with registration, recovery and worker claims."""
        with self.processing_lock(node_uri, timeout_seconds=5) as lease:
            return self._cancel_pending_upserts_locked(node_uri, lease)

    def _cancel_pending_upserts_locked(self, node_uri: str, lease: MemoryProjectionLease) -> list[str]:
        """Cancel exact-URI UPSERT events, including claimed lock files."""
        node_path = self._uri_to_agfs_path(node_uri)
        outbox_dir = node_path + ".outbox"
        try:
            entries = self._client.ls(outbox_dir + "/")
        except Exception as exc:
            if self._is_not_found_error(exc):
                return []
            raise

        cancelled: list[str] = []
        for entry in entries:
            name = str(entry.get("name", "")).rsplit("/", 1)[-1]
            is_dir = entry.get("is_dir", entry.get("isDir", False))
            prepared = _PREPARED_MEMORY.fullmatch(name)
            if is_dir or not name.endswith(".json") or (name.startswith(".") and not prepared):
                continue
            event_path = outbox_dir + "/" + name
            try:
                preparation = self._prepared_memory(outbox_dir, name) if prepared else None
                data = (vars(preparation) if preparation is not None
                        else self._load_event_json(self._client.read(event_path)))
            except Exception as exc:
                if self._is_not_found_error(exc):
                    continue
                raise
            if data.get("uri") != node_uri:
                continue
            if data.get("event_type") not in {
                EventType.UPSERT_CONTEXT.value,
                EventType.UPSERT_DIRECTORY.value,
            }:
                continue
            if data.get("status", "PENDING") not in {"PENDING", "PROCESSING"}:
                continue
            event_id = str(data.get("event_id") or name[:-5])
            if preparation is not None:
                if self._file_present(f"{outbox_dir}/{event_id}.json"):
                    continue  # The live event owns cleanup of both files.
                # Either settled outcome is cancellable. An active merge must
                # keep its replay source until it commits or is fenced as stale.
                self._projection_storage().settle_memory_projection(preparation, lease=lease)
                self._discard_preparation(node_uri, event_id)
            else:
                self._rm_if_present(outbox_dir + "/" + event_id + ".processing")
                if data["event_type"] == EventType.UPSERT_CONTEXT.value:
                    self._cancel_registered_upsert(node_uri, event_id, event_path)
                else:
                    self._rm_if_present(event_path)
            if event_id not in cancelled:
                cancelled.append(event_id)
        return cancelled

    def _cancel_registered_upsert(self, uri: str, event_id: str, event_path: str) -> None:
        """Under the URI lease, stop replay before dropping readiness protection."""
        name = prepared_memory_name(event_id)
        self._rm_if_present(self._uri_to_agfs_path(uri) + ".outbox/" + name)
        queue = self._node_lexical_queue(uri)
        source = f"{queue}/{event_id}.json"
        cancellation = f"{queue}/{_cancel_marker_name(event_id)}"
        if self._file_present(source):
            # Keep the original event bytes and distinguish cancellation by name.
            self._rm_if_present(cancellation)
            self._rm_if_present(f"{queue}/{name}")
            self._client.mv(source, cancellation)
        self._rm_if_present(event_path)
        if not self._rm_if_present(cancellation):
            self._rm_if_present(f"{queue}/{name}")  # Legacy cancellation marker.

    def is_event_current(self, event_id: str, node_uri: str | None = None) -> bool:
        """Return whether an event remains live and is not suppressed by a tombstone."""

        if not node_uri:
            raise ValueError("node_uri is required for AGFS event liveness checks")
        node_path = self._uri_to_agfs_path(node_uri)
        event_path = node_path + ".outbox/" + event_id + ".json"
        try:
            raw = self._client.read(event_path)
            data = self._load_event_json(raw)
        except Exception as exc:
            if self._is_not_found_error(exc):
                return False
            raise

        if data.get("event_type") not in {
            EventType.UPSERT_CONTEXT.value,
            EventType.UPSERT_DIRECTORY.value,
        }:
            return True
        tombstone_path = node_path + ".delete_tombstone.json"
        try:
            raw = self._client.read(tombstone_path)
            marker = self._load_event_json(raw)
            return not (
                marker.get("kind") == "DELETE_TOMBSTONE"
                and marker.get("uri") == node_uri
            )
        except Exception as exc:
            if self._is_not_found_error(exc):
                return True
            raise

    def mark_processing(self, event: OutboxEvent, node_uri: str) -> None:
        """Mark an event as being processed.

        Args:
            event: OutboxEvent to update
            node_uri: URI of the associated node
        """
        node_path = self._uri_to_agfs_path(node_uri)
        event_path = node_path + ".outbox/" + event.event_id + ".json"

        # Update event status
        event.status = "PROCESSING"
        event_json = json.dumps({
            "event_id": event.event_id,
            "event_type": event.event_type,
            "uri": event.uri,
            "payload": event.payload,
            "status": event.status,
            "retry_count": event.retry_count,
            "created_at": event.created_at,
        }, ensure_ascii=False, indent=2)

        self._client.write(event_path, event_json.encode('utf-8'))

    def _done_receipt_path(self, node_uri: str, event_id: str) -> str:
        from fs.agfs_adapter.agfs_context_fs import parse_uri

        account = parse_uri(node_uri)["account"]
        if not event_id or any(char in event_id for char in ("/", "\\", ".")):
            raise ValueError("event identity must be a path component")
        identity = hashlib.sha256((node_uri + "\n" + event_id).encode()).hexdigest()
        return f"{self._mount_prefix}/accounts/{account}/.outbox-done/{identity}.json"

    def _persist_done(self, event: OutboxEvent, node_uri: str) -> None:
        """Publish an account-scoped projection receipt under the processing lease."""
        path = self._done_receipt_path(node_uri, event.event_id)
        receipt = {"event_id": event.event_id, "uri": node_uri, "status": "DONE",
                   "event_type": event.event_type, "completed_at": datetime.now(UTC).isoformat(),
                   "payload_sha256": hashlib.sha256(json.dumps(
                       event.payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()}
        self.ensure_processing_owned(event, node_uri)
        try:
            self._client.mkdir(path.rsplit("/", 1)[0])
        except Exception as exc:
            if "already exists" not in str(exc).lower():
                raise
        temporary = path + "." + uuid.uuid4().hex + ".tmp"
        data = json.dumps(receipt, ensure_ascii=False).encode()
        try:
            self._client.write(temporary, data)
            self.ensure_processing_owned(event, node_uri)
            self._client.mv(temporary, path)
            self.ensure_processing_owned(event, node_uri)
        finally:
            self._rm_if_present(temporary)

    def get_event_status(self, node_uri: str, event_id: str) -> str | None:
        """Read a durable projection receipt or its current queued event."""
        done_path = self._done_receipt_path(node_uri, event_id)
        event_path = self._uri_to_agfs_path(node_uri) + ".outbox/" + event_id + ".json"
        for path in (done_path, event_path, event_path.replace("/.outbox/", "/.outbox/dlq/")):
            try:
                data = self._load_event_json(self._client.read(path))
            except Exception as exc:
                if self._is_not_found_error(exc):
                    continue
                raise
            if data.get("event_id") != event_id or data.get("uri") != node_uri:
                raise ValueError("Outbox receipt identity differs from the requested event")
            return str(data.get("status") or "UNKNOWN")
        return None

    def mark_done(self, event: OutboxEvent, node_uri: str) -> None:
        """Persist completion evidence and remove the live event.

        Args:
            event: OutboxEvent to complete
            node_uri: URI of the associated node
        """
        self.ensure_processing_owned(event, node_uri)
        node_path = self._uri_to_agfs_path(node_uri)
        event_path = node_path + ".outbox/" + event.event_id + ".json"
        processing_path = node_path + ".outbox/" + event.event_id + ".processing"

        if event.event_type == EventType.EXTRACT_AGENT_MEMORY.value:
            with self._agent_event_lock(event):
                self._check_agent_lease(event)
                audit = {key: event.payload[key] for key in ("trace_uri", "value_reviews") if key in event.payload}
                self._client.write(node_path + ".agent_memory_done", json.dumps(audit, ensure_ascii=False).encode())
                self._persist_done(event, node_uri)
                self._remove_agent_event_files(event)
            return

        if event.event_type != EventType.DELETE_CONTEXT.value:
            self._persist_done(event, node_uri)
            if event.event_type == EventType.UPSERT_CONTEXT.value:
                self._finish_lexical_pending(node_uri, event.event_id)
            if getattr(event, "_outbox_processing_lease", None) is not None:
                self._remove_processing_file(event_path, event, node_uri)
                self._remove_processing_file(processing_path, event, node_uri)
                return
            for path in (event_path, processing_path):
                self.ensure_processing_owned(event, node_uri)
                try:
                    self._rm_if_present(path)
                except Exception:
                    pass
            return

        # Keep the live event available until payload cleanup is verified and
        # the tombstone records that acknowledgement has started.  A crash
        # after the event removal is then recoverable from ACKNOWLEDGING.
        self._verify_delete_payload_absent(node_uri)
        has_tombstone = self._transition_delete_tombstone_to_acknowledging(
            event,
            node_uri,
        )
        self._persist_done(event, node_uri)

        if not has_tombstone:
            # Generic DELETE events predate the durable resource tombstone
            # protocol.  Preserve their existing strict lock cleanup.
            self._remove_processing_file(event_path, event, node_uri)
            self._remove_processing_file(processing_path, event, node_uri)
            self.ensure_processing_owned(event, node_uri)
            self._cleanup_empty_outbox_directory(node_uri)
            return

        if not self._remove_acknowledged_delete_event(event_path, node_uri, event):
            return

        # Once event removal succeeds, do not raise back into the worker: its
        # generic error path would recreate the DELETE event and race with
        # ACKNOWLEDGING recovery.  The marker remains a durable recovery token
        # if any best-effort cleanup below is interrupted or fails.
        try:
            self._remove_processing_file(processing_path, event, node_uri)
        except Exception as exc:
            logger.warning(
                "Failed to remove DELETE processing lock for %s: %s",
                node_uri,
                exc,
            )
            return
        try:
            self.ensure_processing_owned(event, node_uri)
            self._cleanup_empty_outbox_directory(node_uri)
        except Exception as exc:
            logger.warning(
                "Failed to clean empty DELETE Outbox for %s: %s",
                node_uri,
                exc,
            )
            return
        try:
            self._remove_processing_file(node_path + self._DELETE_TOMBSTONE_NAME, event, node_uri)
        except Exception as exc:
            logger.warning(
                "Failed to remove acknowledged DELETE tombstone for %s: %s",
                node_uri,
                exc,
            )

    def _remove_acknowledged_delete_event(
        self,
        event_path: str,
        node_uri: str,
        event: OutboxEvent,
    ) -> bool:
        """Remove the live DELETE event without replaying an ambiguous delete."""

        try:
            self._remove_processing_file(event_path, event, node_uri)
            return True
        except Exception as exc:
            if self._is_not_found_error(exc):
                return True

            # A lost response may mean the durable remove succeeded.  Re-read
            # before propagating: recreating an event that is already absent
            # would let an old DELETE replay after lazy ACK recovery releases
            # the URI for a new write.
            try:
                self._client.read(event_path)
            except Exception as verify_exc:
                if self._is_not_found_error(verify_exc):
                    logger.warning(
                        "DELETE event removal returned an error but %s is absent",
                        node_uri,
                    )
                    return True
                logger.warning(
                    "DELETE event removal outcome is unknown for %s; "
                    "retaining ACKNOWLEDGING state",
                    node_uri,
                )
                return False

            # The event is confirmed live, so the worker may safely use its
            # normal retry path while ACKNOWLEDGING continues to block writes.
            raise

    def _verify_delete_payload_absent(self, node_uri: str) -> None:
        """Fail before acknowledgement while any node payload may remain."""

        node_path = self._uri_to_agfs_path(node_uri)
        for name in self._NODE_PAYLOAD_NAMES:
            try:
                self._client.read(node_path + name)
            except Exception as exc:
                if self._is_not_found_error(exc):
                    continue
                raise
            raise RuntimeError(
                f"cannot acknowledge DELETE_CONTEXT while payload exists: {name}"
            )

    def _transition_delete_tombstone_to_acknowledging(
        self,
        event: OutboxEvent,
        node_uri: str,
    ) -> bool:
        """Atomically publish the recoverable DELETE acknowledgement state."""

        node_path = self._uri_to_agfs_path(node_uri)
        tombstone_path = node_path + self._DELETE_TOMBSTONE_NAME
        try:
            raw = self._client.read(tombstone_path)
        except Exception as exc:
            if self._is_not_found_error(exc):
                return False
            raise

        try:
            marker = self._load_event_json(raw)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("invalid durable delete tombstone") from exc
        if (
            marker.get("kind") != "DELETE_TOMBSTONE"
            or marker.get("uri") != node_uri
            or marker.get("delete_event_id") != event.event_id
        ):
            raise RuntimeError("durable delete tombstone does not match event")

        status = marker.get("status", self._DELETE_TOMBSTONE_PENDING)
        if status == self._DELETE_TOMBSTONE_ACKNOWLEDGING:
            return True
        if status != self._DELETE_TOMBSTONE_PENDING:
            raise RuntimeError("durable delete tombstone has invalid status")

        acknowledging = dict(marker)
        acknowledging["status"] = self._DELETE_TOMBSTONE_ACKNOWLEDGING
        temp_path = tombstone_path + f".tmp-{uuid.uuid4().hex}"
        encoded = json.dumps(
            acknowledging,
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        if getattr(event, "_outbox_processing_lease", None) is not None:
            self._write_processing_file(tombstone_path, encoded, event, node_uri)
            return True
        self._client.write(temp_path, encoded)
        try:
            self._client.mv(temp_path, tombstone_path)
        except Exception:
            try:
                self._client.rm(temp_path)
            except Exception:
                pass
            raise
        return True

    def _cleanup_empty_outbox_directory(self, node_uri: str) -> None:
        """Remove an empty Outbox without recursively deleting the node."""

        node_path = self._uri_to_agfs_path(node_uri)
        outbox_dir = node_path + ".outbox"
        try:
            entries = self._client.ls(outbox_dir + "/")
            remaining = [
                entry
                for entry in entries
                if entry.get("name") not in {"", ".", ".."}
            ]
            if not remaining:
                self._rm_if_present(outbox_dir, recursive=True)
        except Exception as exc:
            if self._is_not_found_error(exc):
                return
            raise

    def list_pending(self, account_id: str) -> list[tuple[str, "OutboxEvent"]]:
        """Scan AGFS for all pending OutboxEvents under an account.

        Scans /accounts/{account_id}/**/.outbox/*.json (excluding dlq/).
        Returns list of (node_uri, OutboxEvent) tuples.
        """
        results: list[tuple[str, OutboxEvent]] = []
        prefix = self._mount_prefix + f"/accounts/{account_id}/"
        try:
            self._scan_outbox_recursive(prefix, results)
        except Exception:
            pass
        if self._invalidate_lexical_scopes is not None:
            try:
                self._reconcile_lexical_queue(account_id, {event.event_id + ".json" for _, event in results})
            except Exception:
                logger.warning("Unable to reconcile lexical pending events for %s", account_id, exc_info=True)
        return sorted(results, key=lambda item: (item[1].created_at, item[1].event_id))

    def list_pending_events(self, references) -> list[tuple[str, "OutboxEvent"]]:
        """Load the durable events recorded by the current write invocation."""
        results = []
        for node_uri, event_id in dict.fromkeys(references):
            path = self._uri_to_agfs_path(node_uri) + ".outbox"
            if not event_id or any(char in event_id for char in ("/", "\\", ".")):
                raise ValueError("event identity must be a path component")
            entries = [{"name": event_id + ".json"}]
            before = len(results)
            self._collect_outbox_events(path, entries, results)
            if len(results) == before and self._try_recover_memory(path, prepared_memory_name(event_id)):
                self._collect_outbox_events(path, entries, results)
        return results

    def count_unfinished(self, account_id: str | None = None, *, event_type: str | None = None) -> dict[str, int]:
        """Count every live account Outbox event without claiming it.

        This deliberately differs from :meth:`list_pending`: active processing
        locks and retry-delayed events are unfinished index work even though a
        worker must not claim them again.  The counter is used only for
        freshness reporting, so an incomplete AGFS scan raises rather than
        reporting a false idle state.
        """

        self._validate_account_id(account_id)
        counts = {"pending": 0, "processing": 0}
        prefix = self._mount_prefix + f"/accounts/{account_id}/"
        try:
            entries = self._client.ls(prefix)
        except Exception as exc:
            if self._is_not_found_error(exc):
                return {"pending": 0, "processing": 0, "total": 0}
            raise
        self._count_unfinished_entries(prefix, entries, counts, event_type)
        counts["total"] = counts["pending"] + counts["processing"]
        return counts

    @staticmethod
    def _validate_account_id(account_id: str | None) -> None:
        if (
            not isinstance(account_id, str)
            or not account_id.strip()
            or ".." in account_id
            or "/" in account_id
            or "\\" in account_id
        ):
            raise ValueError("account_id is invalid")

    def _count_unfinished_recursive(self, path: str, counts: dict[str, int], event_type: str | None) -> None:
        try:
            entries = self._client.ls(path)
        except Exception as exc:
            name = path.rstrip("/").rsplit("/", 1)[-1]
            if self._is_resource_lock_directory(name) and (
                self._is_not_found_error(exc) or "no such directory" in str(exc).lower()
            ):
                return
            raise
        self._count_unfinished_entries(path, entries, counts, event_type)

    @staticmethod
    def _is_resource_lock_directory(name: str) -> bool:
        """Identify mutation lease names whose directory can disappear mid-scan."""

        if not name.startswith("."):
            return False
        for suffix in (".resource-mutation-lock", ".update-lock"):
            if name.endswith(suffix) and len(name) > len(suffix) + 1:
                return True
        for marker in (".resource-mutation-lock-", ".update-lock-"):
            prefix, separator, token = name.rpartition(marker)
            if (
                separator
                and len(prefix) > 1
                and len(token) == 32
                and all(char in "0123456789abcdef" for char in token)
            ):
                return True
        return False

    @staticmethod
    def _is_atomic_resource_staging_directory(name: str) -> bool:
        """Skip processing leases and unpublished code or memory creates."""

        if re.fullmatch(r"\.outbox-processing-[0-9a-f]{64}\.resource-mutation-lock(?:-[0-9a-f]{32})?", name):
            return True
        prefix, separator, token = name.rpartition(".resource-create-")
        if not separator:
            prefix, separator, token = name.rpartition(".create-")
        return bool(
            separator
            and prefix.startswith(".")
            and len(prefix) > 1
            and len(token) == 32
            and all(char in "0123456789abcdef" for char in token)
        )

    def _count_unfinished_entries(
        self,
        path: str,
        entries: list[dict],
        counts: dict[str, int],
        event_type: str | None,
    ) -> None:
        """Walk an account tree and count live Outbox records exactly once."""

        if ".." in path:
            raise ValueError("invalid Outbox scan path")
        for entry in entries:
            name = str(entry.get("name", "")).rsplit("/", 1)[-1]
            if not name or name in {".", ".."}:
                continue
            is_dir = bool(entry.get("is_dir", entry.get("isDir", False)))
            child_path = path.rstrip("/") + "/" + name
            if is_dir and name == ".outbox":
                self._count_unfinished_outbox(child_path, counts, event_type)
            elif (
                is_dir
                and name not in {".outbox", ".outbox-done", ".write_operations", LEXICAL_OUTBOX_DIR}
                and not self._is_atomic_resource_staging_directory(name)
            ):
                self._count_unfinished_recursive(child_path + "/", counts, event_type)

    def _count_unfinished_outbox(self, outbox_path: str, counts: dict[str, int], event_type: str | None) -> None:
        """Count pending and processing files, including locks and retries."""

        entries = self._client.ls(outbox_path + "/")
        files = {
            str(entry.get("name", "")).rsplit("/", 1)[-1]
            for entry in entries if not entry.get("is_dir", entry.get("isDir", False))
        }
        processing_ids = {name[:-11] for name in files if name.endswith(".processing")}
        live = {name for name in files if name.endswith(".json") and not name.startswith(".")}
        for name in files:
            prepared = _PREPARED_MEMORY.fullmatch(name)
            if not prepared:
                continue
            live_name = prepared.group(1) + ".json"
            try:
                event = self._prepared_memory(outbox_path, name)
                if live_name in live or event_type not in (None, event.event_type):
                    continue
                if self.get_event_status(event.uri, event.event_id) is None:
                    state = self._projection_storage().memory_projection_state(event)
                    if state in ("committed", "unsettled"):
                        counts["pending"] += 1
                    continue
            except Exception as exc:
                if not self._is_not_found_error(exc):
                    raise
            # Promotion may have replaced the preparation since ls().
            live.add(live_name)
        for name in live:
            event_id = name[:-5]
            try:
                raw = self._client.read(outbox_path.rstrip("/") + "/" + name)
            except Exception as exc:
                if self._is_not_found_error(exc):
                    continue
                raise
            data = self._load_event_json(raw)
            if data.get("event_id") != event_id:
                raise ValueError("Outbox event id does not match its file name")
            if event_type is not None and data.get("event_type") != event_type:
                continue
            status = data.get("status", "PENDING")
            if status == "PROCESSING" or event_id in processing_ids:
                counts["processing"] += 1
            elif status == "PENDING":
                counts["pending"] += 1
            else:
                raise ValueError("Outbox event has an invalid live status")

    def _scan_outbox_recursive(self, path: str, results: list) -> None:
        """Recursively scan directory for .outbox/ event files.

        SECURITY: Skips paths containing '..' to prevent path traversal.
        Skips events with active .processing locks (default 300s timeout).
        """
        # SECURITY: Skip paths with traversal patterns
        if ".." in path:
            return

        try:
            entries = self._client.ls(path)
        except Exception:
            return

        for entry in entries:
            name = entry.get("name", "")
            is_dir = entry.get("is_dir", entry.get("isDir", False))
            child_path = path.rstrip("/") + "/" + name
            if is_dir and name == ".outbox":
                try:
                    ev_entries = self._client.ls(child_path + "/")
                except Exception:
                    continue
                for item in list(ev_entries):
                    published = self._try_recover_memory(child_path, item.get("name", ""))
                    if published:
                        ev_entries.append({"name": published})
                self._collect_outbox_events(child_path, ev_entries, results)
            elif (
                is_dir
                and name not in (".outbox", ".outbox-done", "dlq", ".write_operations", LEXICAL_OUTBOX_DIR)
                and not self._is_atomic_resource_staging_directory(str(name))
            ):
                self._scan_outbox_recursive(child_path + "/", results)

    def _collect_outbox_events(self, outbox_path: str, entries: list[dict], results: list) -> None:
        """Collect pending OutboxEvents from a single .outbox directory."""
        for entry in entries:
            ev_name = entry.get("name", "")
            is_dir = entry.get("is_dir", entry.get("isDir", False))
            if is_dir or not ev_name.endswith(".json"):
                continue
            if ev_name.startswith("."):
                continue

            ev_path = outbox_path.rstrip("/") + "/" + ev_name
            try:
                raw = self._client.read(ev_path)
                data = json.loads(raw.decode("utf-8"))
                if "/dlq/" in ev_path:
                    continue

                event_id = data["event_id"]
                processing_path = outbox_path.rstrip("/") + "/" + event_id + ".processing"
                has_active_lock = False
                try:
                    lock_raw = self._client.read(processing_path)
                    lock_data = json.loads(lock_raw.decode("utf-8"))
                    acquired_at = lock_data.get("acquired_at", "")
                    try:
                        lock_time = datetime.fromisoformat(acquired_at)
                        elapsed = (datetime.now(UTC) - lock_time).total_seconds()
                        if elapsed < 300:
                            has_active_lock = True
                    except (ValueError, KeyError):
                        pass
                except Exception:
                    pass

                if has_active_lock:
                    continue

                next_retry_at_str = data.get("next_retry_at", "")
                if next_retry_at_str:
                    try:
                        next_retry_time = datetime.fromisoformat(next_retry_at_str)
                        if datetime.now(UTC) < next_retry_time:
                            continue
                    except ValueError:
                        pass

                event = OutboxEvent(
                    event_id=data["event_id"],
                    event_type=data["event_type"],
                    uri=data["uri"],
                    payload=data.get("payload", {}),
                    status=data.get("status", "PENDING"),
                    retry_count=data.get("retry_count", 0),
                    created_at=data.get("created_at", ""),
                    next_retry_at=next_retry_at_str,
                )
                results.append((event.uri, event))
            except Exception:
                pass

    def move_to_dlq(self, event: "OutboxEvent", node_uri: str) -> None:
        """Move a failed event to the dead letter queue."""
        self.ensure_processing_owned(event, node_uri)
        node_path = self._uri_to_agfs_path(node_uri)
        src_path = node_path + ".outbox/" + event.event_id + ".json"
        dlq_dir = node_path + ".outbox/dlq/"
        dlq_path = dlq_dir + event.event_id + ".json"
        try:
            self._client.mkdir(dlq_dir.rstrip("/"))
        except Exception:
            pass
        event.status = "FAILED"
        data = json.dumps({
            "event_id": event.event_id,
            "event_type": event.event_type,
            "uri": event.uri,
            "payload": event.payload,
            "status": event.status,
            "retry_count": event.retry_count,
            "created_at": event.created_at,
            "next_retry_at": event.next_retry_at,
        }, ensure_ascii=False, indent=2)
        self._write_processing_file(dlq_path, data.encode("utf-8"), event, node_uri)
        self.ensure_processing_owned(event, node_uri)
        try:
            self._remove_processing_file(src_path, event, node_uri)
        except Exception:
            pass

    def increment_retry(
        self,
        event: "OutboxEvent",
        node_uri: str,
        next_retry_at: datetime | None = None,
    ) -> None:
        """Increment retry_count and re-write event file.

        Args:
            event: OutboxEvent to update
            node_uri: URI of the associated node
            next_retry_at: Optional datetime for scheduled retry (exponential backoff)
        """
        self._reschedule(event, node_uri, next_retry_at, retry_increment=1)

    def defer(self, event: OutboxEvent, node_uri: str, next_retry_at: datetime) -> None:
        self._reschedule(event, node_uri, next_retry_at, retry_increment=0)
        self.release(event, node_uri)

    def _reschedule(self, event, node_uri, next_retry_at, *, retry_increment):
        self.ensure_processing_owned(event, node_uri)
        node_path = self._uri_to_agfs_path(node_uri)
        event_path = node_path + ".outbox/" + event.event_id + ".json"
        event.retry_count += retry_increment
        event.status = "PENDING"
        if next_retry_at:
            event.next_retry_at = next_retry_at.isoformat()
        self._write_processing_file(event_path, serialize_outbox_event(event), event, node_uri, replace_existing=True)

    def try_acquire(
        self,
        event: "OutboxEvent",
        node_uri: str,
        worker_id: str,
        timeout_seconds: int = 300,
    ) -> bool:
        self.ensure_processing_owned(event, node_uri)
        if event.event_type == EventType.EXTRACT_AGENT_MEMORY.value:
            with self._agent_event_lock(event):
                if self._cleanup_completed_agent_event(event) or not self.is_event_current(event.event_id, node_uri):
                    return False
                return self._try_acquire(event, node_uri, worker_id, timeout_seconds)
        return self._try_acquire(event, node_uri, worker_id, timeout_seconds)

    def _try_acquire(
        self,
        event: "OutboxEvent",
        node_uri: str,
        worker_id: str,
        timeout_seconds: int = 300,
    ) -> bool:
        """Atomically claim an event for processing.

        Creates .outbox/{event_id}.processing lock file.
        Returns False if already locked by another worker within timeout.

        Args:
            event: OutboxEvent to acquire
            node_uri: URI of the associated node
            worker_id: Unique identifier for the processing worker
            timeout_seconds: Seconds before a stale lock is considered expired

        Returns:
            True if lock was acquired, False if already locked
        """
        if (
            event.event_type == EventType.DELETE_CONTEXT.value
            and event.payload.get("durable_delete") is True
        ):
            # Durable DELETE acknowledgement may remove the tombstone.  Cancel
            # every older UPSERT before the DELETE can be claimed so an
            # in-flight stale write will fail its event-liveness check even
            # after acknowledgement releases the URI.
            self.cancel_pending_upserts(node_uri)

        node_path = self._uri_to_agfs_path(node_uri)
        processing_path = node_path + ".outbox/" + event.event_id + ".processing"

        # Check if lock already exists
        try:
            raw = self._client.read(processing_path)
            lock_data = json.loads(raw.decode("utf-8"))
            acquired_at = lock_data.get("acquired_at", "")

            # Parse timestamp to check if expired
            try:
                lock_time = datetime.fromisoformat(acquired_at)
                elapsed = (datetime.now(UTC) - lock_time).total_seconds()
                if elapsed < timeout_seconds:
                    # Lock is still valid
                    return False
            except (ValueError, KeyError):
                # Invalid timestamp, treat as expired
                pass
        except Exception:
            # Lock file doesn't exist, can acquire
            pass

        # Create lock file
        lock_data = {
            "worker_id": worker_id,
            "acquired_at": datetime.now(UTC).isoformat(),
        }
        self._write_processing_file(
            processing_path,
            json.dumps(lock_data, ensure_ascii=False).encode("utf-8"),
            event,
            node_uri,
        )
        return True

    def release(self, event: "OutboxEvent", node_uri: str) -> None:
        """Release the processing lock. Called on success or exception.

        Removes the .outbox/{event_id}.processing lock file.

        Args:
            event: OutboxEvent to release
            node_uri: URI of the associated node
        """
        self.ensure_processing_owned(event, node_uri)
        node_path = self._uri_to_agfs_path(node_uri)
        processing_path = node_path + ".outbox/" + event.event_id + ".processing"

        try:
            self._remove_processing_file(processing_path, event, node_uri)
        except Exception:
            # Lock file may have been removed already, silently ignore
            pass
