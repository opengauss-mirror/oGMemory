"""Coordinate memory archival with index outbox registration."""

from contextlib import nullcontext
from copy import deepcopy

from core.errors import OutboxPublishOutcomeUnknownError
from core.interfaces import ContextFS
from core.logging_config import get_logger
from core.models import ContextNode, RequestContext

logger = get_logger(__name__)


def archive_memory(fs: ContextFS, outbox, node: ContextNode, ctx: RequestContext) -> str | None:
    """Archive an authorized memory and roll back only on definite registration failure."""
    uri = node.uri
    original = deepcopy(node)
    guard = getattr(fs, "memory_archive_guard", None)
    protection = guard(original, ctx, outbox) if callable(guard) and outbox is not None else nullcontext()
    with protection as rollback:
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
        except OutboxPublishOutcomeUnknownError:
            # The worker may already have a durable event that removes this projection.
            raise
        except Exception:
            try:
                if rollback is not None:
                    rollback()
                else:
                    fs.write_node(original, ctx)
            except Exception:
                logger.exception("forget_memory rollback failed after outbox registration error uri=%s", uri)
            raise
