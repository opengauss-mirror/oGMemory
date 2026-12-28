"""Immutable database identity shared by request and worker transactions."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
from typing import Literal

from core.models import Role


def _identity(value: str, name: str, *, optional: bool = False) -> None:
    if not isinstance(value, str) or (not optional and not value) or any(ord(c) < 32 for c in value):
        raise ValueError(f"{name} must be a valid identity")


@dataclass(frozen=True)
class DBTenantScope:
    account_id: str
    scope_mode: Literal["strict", "tenant_admin", "system_worker"] = "strict"
    owner_spaces: tuple[str, ...] = ()
    user_id: str = ""
    user_generation: str = ""
    worker_mode: Literal["", "tenant_purge", "archive_evidence"] = ""
    agent_id: str = ""

    def __post_init__(self):
        _identity(self.account_id, "account_id")
        _identity(self.user_id, "user_id", optional=True)
        _identity(self.user_generation, "user_generation", optional=True)
        _identity(self.agent_id, "agent_id", optional=True)
        if self.scope_mode not in {"strict", "tenant_admin", "system_worker"}:
            raise ValueError("Unknown database scope mode")
        if self.worker_mode and {"tenant_purge": "system_worker", "archive_evidence": "strict"}.get(
            self.worker_mode
        ) != self.scope_mode:
            raise ValueError("Invalid database worker mode")
        owners = tuple(dict.fromkeys(self.owner_spaces))
        for owner in owners:
            _identity(owner, "owner_space")
            kind, separator, identity = owner.partition(":")
            if not separator or not identity or kind not in {"user", "agent", "space", "resource", "kb"}:
                raise ValueError("Invalid owner_space")
        object.__setattr__(self, "owner_spaces", owners)

    @classmethod
    def from_context(cls, ctx, *, user_generation: str = "") -> DBTenantScope:
        owners = list(ctx.visible_owner_spaces)
        if not owners:
            if ctx.user_id:
                owners.append(f"user:{ctx.user_id}")
            if ctx.agent_id:
                owners.append(f"agent:{ctx.agent_id}")
        owners.append(f"resource:{ctx.account_id}")
        role = Role(ctx.role)
        return cls(
            account_id=ctx.account_id,
            scope_mode="tenant_admin" if role in {Role.ROOT, Role.ADMIN} else "strict",
            owner_spaces=tuple(owners),
            user_id=ctx.user_id,
            user_generation=user_generation,
            agent_id=ctx.agent_id,
        )

    def settings(self) -> tuple[tuple[str, str], ...]:
        owners = "{" + ",".join('"' + owner.replace("\\", "\\\\").replace('"', '\\"') + '"'
                                  for owner in self.owner_spaces) + "}"
        return (
            ("app.account_id", self.account_id),
            ("app.scope_mode", self.scope_mode),
            ("app.owner_spaces", owners),
            ("app.user_id", self.user_id),
            ("app.agent_id", self.agent_id),
            ("app.user_generation", self.user_generation),
            ("app.worker_mode", self.worker_mode),
        )


_current_scope: ContextVar[DBTenantScope | None] = ContextVar("database_tenant_scope", default=None)


def current_tenant_scope() -> DBTenantScope | None:
    return _current_scope.get()


def account_fence_key(account_id: str) -> int:
    _identity(account_id, "account_id")
    return int.from_bytes(hashlib.sha256(("ogmemory:tenant:" + account_id).encode()).digest()[:8],
                          "big", signed=True)


@contextmanager
def tenant_scope(scope: DBTenantScope):
    token = _current_scope.set(scope)
    try:
        yield scope
    finally:
        _current_scope.reset(token)
