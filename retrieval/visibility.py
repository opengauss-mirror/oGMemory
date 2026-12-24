"""Deadline-aware visibility checks shared by retrieval stages."""

from collections.abc import Callable

from core.models import RequestContext
from core.operation_deadline import check_deadline


def visible_before_deadline(is_visible: Callable[[str, RequestContext], bool], uri: str, ctx: RequestContext) -> bool:
    """Do not start a visibility read or accept its result after expiry."""
    check_deadline()
    allowed = is_visible(uri, ctx)
    check_deadline()
    return allowed
