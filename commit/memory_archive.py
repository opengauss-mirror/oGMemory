"""Coordinate memory archival with index outbox registration."""

from contextlib import ExitStack
from copy import deepcopy

from core.errors import ConcurrentModificationError
from core.interfaces import ContextFS
from core.logging_config import get_logger
from core.models import ContextNode, RequestContext

logger = get_logger(__name__)


def _has_bound_projection(fs, outbox, node: ContextNode) -> bool:
    if not node.metadata.get("_projection_event_id"):
        return False

    try:
        from commit.outbox_store import OutboxStore
        from fs.agfs_adapter import AGFSContextFS
    except ImportError:  # AGFS is optional.
        return False
    return isinstance(fs, AGFSContextFS) and isinstance(outbox, OutboxStore)


def archive_memory(fs: ContextFS, outbox, node: ContextNode, ctx: RequestContext) -> str | None:
    """Archive an authorized memory and undo the archive if registration fails."""
    uri = node.uri
    with ExitStack() as locks:
        lease = None
        if _has_bound_projection(fs, outbox, node):
            # Exclude deletion first, then prevent recovery of a provisional archive.
            locks.enter_context(fs.memory_identity_lock(uri.rsplit("/", 1)[0], ctx))
            lease = locks.enter_context(outbox.processing_lock(uri, timeout_seconds=5))
            original = fs.read_node(uri, ctx)
            if original.metadata.get("_projection_event_id") != node.metadata["_projection_event_id"]:
                raise ConcurrentModificationError(uri, node.metadata["version"], original.metadata["version"])
        else:
            original = deepcopy(node)

        fs.archive_node(uri, ctx)
        if outbox is None:
            return None

        try:
            if original.metadata.get("agent_memory_version") == 1:
                from index.index_record_builder import agent_memory_index_ids

                event = outbox.register_archive(uri, ctx, record_ids=agent_memory_index_ids(original))
            else:
                event = outbox.register_archive(uri, ctx)
            return getattr(event, "event_id", None)
        except Exception:
            try:
                if lease is not None:
                    lease.ensure_owned()
                    fs.rollback_memory_archive(original, ctx)
                else:
                    fs.write_node(original, ctx)
            except Exception:
                logger.exception("forget_memory rollback failed after outbox registration error uri=%s", uri)
            raise
