"""Session pending-write and compaction-retry orchestration for QwenPaw."""

import logging

from .client import compact_after_wait

logger = logging.getLogger(__name__)


async def flush_pending(client, identity, state, checkpoint=None):
    try:
        if state.get("compact_retry"):
            await compact_after_wait(client, identity)
            state.pop("compact_retry", None)
        while state["pending"]:
            await client.post("/api/v1/after_turn", identity, state["pending"][0])
            state["pending"].pop(0)
        if state.pop("compact_pending", False):
            state["compact_retry"] = True
            if checkpoint:
                await checkpoint()
            await compact_after_wait(client, identity)
            state.pop("compact_retry", None)
    except Exception as exc:
        logger.warning("oGMemory write retained for retry: %s", type(exc).__name__)
