"""Thread-safe ContextVar propagation for billing attribution."""

from __future__ import annotations

import contextvars
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class BillingContext:
    """Tenant and execution metadata propagated across sync and async billing hops."""

    account_id: str
    user_id: str = ""
    agent_id: str = ""
    session_id: str = ""
    trace_id: str = ""
    transport: str = "http"  # "http" | "mcp" | "sdk" | "worker"
    stage: str = ""
    client_request_id: str = ""
    billing_mode: str = "managed"
    role: str = "MEMBER"


_active_billing_context: contextvars.ContextVar[BillingContext | None] = contextvars.ContextVar(
    "ogmem_billing_context",
    default=None,
)

_active_quota_warning: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "ogmem_billing_quota_warning",
    default=None,
)


def record_quota_warning(header_value: str | None) -> None:
    """Attach a quota warning value onto the current request execution context."""
    _active_quota_warning.set(header_value)


def get_quota_warning() -> str | None:
    """Return any quota warning flagged during the current request."""
    return _active_quota_warning.get()


def clear_quota_warning() -> None:
    """Reset the active quota warning value."""
    _active_quota_warning.set(None)


def current_billing_context() -> BillingContext | None:
    """Return the active BillingContext for this thread / coroutine, if any."""
    return _active_billing_context.get()


def billing_transport(*, default: str) -> str:
    """Use the active request transport or the caller's protocol default."""
    active = current_billing_context()
    return active.transport if active is not None else default


def billing_context_from_request_context(
    ctx: Any,
    *,
    transport: str | None = None,
    stage: str | None = None,
    client_request_id: str | None = None,
    billing_mode: str | None = None,
) -> BillingContext:
    """Build a BillingContext from a core RequestContext or existing BillingContext."""
    existing = _active_billing_context.get()
    if isinstance(ctx, BillingContext):
        return replace(
            ctx,
            transport=transport or ctx.transport,
            stage=stage if stage is not None else ctx.stage,
            client_request_id=(
                client_request_id if client_request_id is not None else ctx.client_request_id
            ),
            billing_mode=billing_mode or ctx.billing_mode,
        )
    role_val = getattr(ctx, "role", "MEMBER")
    role_str = role_val.value if hasattr(role_val, "value") else str(role_val or "MEMBER")
    acct = str(getattr(ctx, "account_id", "") or "")
    same_acct = existing is not None and (not acct or not existing.account_id or existing.account_id == acct)
    return BillingContext(
        account_id=acct,
        user_id=str(getattr(ctx, "user_id", "") or ""),
        agent_id=str(getattr(ctx, "agent_id", "") or ""),
        session_id=str(getattr(ctx, "session_id", "") or ""),
        trace_id=str(getattr(ctx, "trace_id", "") or ""),
        transport=transport or (existing.transport if existing else "http"),
        stage=stage if stage is not None else (existing.stage if same_acct else ""),
        client_request_id=(
            client_request_id
            if client_request_id is not None
            else (existing.client_request_id if same_acct else "")
        ),
        billing_mode=billing_mode or (existing.billing_mode if same_acct else "managed"),
        role=role_str,
    )


def copy_billing_context(
    ctx: Any = None,
    *,
    transport: str | None = None,
    stage: str | None = None,
    client_request_id: str | None = None,
    billing_mode: str | None = None,
) -> BillingContext | None:
    """Snapshot the active or supplied context for cross-thread propagation."""
    source = ctx if ctx is not None else _active_billing_context.get()
    if source is None:
        return None
    return billing_context_from_request_context(
        source,
        transport=transport,
        stage=stage,
        client_request_id=client_request_id,
        billing_mode=billing_mode,
    )


@contextmanager
def billing_scope(
    ctx: Any = None,
    *,
    account_id: str | None = None,
    user_id: str | None = None,
    agent_id: str | None = None,
    session_id: str | None = None,
    trace_id: str | None = None,
    transport: str | None = None,
    stage: str | None = None,
    client_request_id: str | None = None,
    billing_mode: str | None = None,
    role: str | None = None,
):
    """Bind a BillingContext onto the current execution context."""
    if ctx is not None:
        bound = billing_context_from_request_context(
            ctx,
            transport=transport,
            stage=stage,
            client_request_id=client_request_id,
            billing_mode=billing_mode,
        )
        if account_id is not None and bound.account_id and str(account_id) != bound.account_id:
            bound = BillingContext(
                account_id=str(account_id),
                user_id=str(user_id or ""),
                agent_id=str(agent_id or ""),
                session_id=str(session_id or ""),
                trace_id=str(trace_id or ""),
                transport=transport or bound.transport,
                stage=stage or "",
                client_request_id=client_request_id or "",
                billing_mode=billing_mode or "managed",
                role=str(role or "MEMBER"),
            )
        else:
            if account_id is not None:
                bound = replace(bound, account_id=str(account_id))
            if user_id is not None:
                bound = replace(bound, user_id=str(user_id))
            if agent_id is not None:
                bound = replace(bound, agent_id=str(agent_id))
            if session_id is not None:
                bound = replace(bound, session_id=str(session_id))
            if trace_id is not None:
                bound = replace(bound, trace_id=str(trace_id))
            if role is not None:
                bound = replace(bound, role=str(role))
    else:
        existing = _active_billing_context.get()
        same_acct = (
            existing is not None
            and (account_id is None or not existing.account_id or str(account_id) == existing.account_id)
        )
        if existing is not None and same_acct:
            bound = replace(
                existing,
                account_id=str(account_id) if account_id is not None else existing.account_id,
                user_id=str(user_id) if user_id is not None else existing.user_id,
                agent_id=str(agent_id) if agent_id is not None else existing.agent_id,
                session_id=str(session_id) if session_id is not None else existing.session_id,
                trace_id=str(trace_id) if trace_id is not None else existing.trace_id,
                transport=transport or existing.transport,
                stage=stage if stage is not None else existing.stage,
                client_request_id=(
                    client_request_id
                    if client_request_id is not None
                    else existing.client_request_id
                ),
                billing_mode=billing_mode or existing.billing_mode,
                role=str(role) if role is not None else existing.role,
            )
        else:
            bound = BillingContext(
                account_id=str(account_id or ""),
                user_id=str(user_id or ""),
                agent_id=str(agent_id or ""),
                session_id=str(session_id or ""),
                trace_id=str(trace_id or ""),
                transport=transport or (existing.transport if existing is not None else "worker"),
                stage=stage or "",
                client_request_id=client_request_id or "",
                billing_mode=billing_mode or "managed",
                role=str(role or "MEMBER"),
            )
    token = _active_billing_context.set(bound)
    try:
        yield bound
    finally:
        _active_billing_context.reset(token)


def run_in_billing_context(
    ctx: BillingContext | Any | None,
    stage: str,
    fn: Callable[..., T],
    *args: Any,
    transport: str | None = None,
    **kwargs: Any,
) -> T:
    """Execute ``fn`` inside an explicit BillingContext on a worker/background thread."""
    if ctx is None:
        return fn(*args, **kwargs)
    with billing_scope(ctx, stage=stage, transport=transport):
        return fn(*args, **kwargs)
