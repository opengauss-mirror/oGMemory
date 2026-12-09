"""Tenant scope shared by persistent retrieval projections."""

from contextlib import contextmanager

from core.tenant_scope import DBTenantScope, current_tenant_scope, tenant_scope
from fs.sql_adapter.pool import PoolAdapterMixin


def account_filter(filters):
    account = filters.get("account_id")
    if not isinstance(account, str) or not account:
        raise ValueError("index access requires one account_id")
    return account


def index_scope(filters, *, require_owner=False):
    account = account_filter(filters)
    owners = filters.get("owner_space")
    owners = (owners,) if isinstance(owners, str) else tuple(owners or ())
    owners = tuple(dict.fromkeys(
        "user:" + owner[5:] if owner.startswith("user_") else
        "agent:" + owner[6:] if owner.startswith("agent_") else owner
        for owner in owners
    ))
    DBTenantScope(account, "strict", owners)
    active = current_tenant_scope()
    if active is not None:
        if active.account_id != account:
            raise PermissionError("index account differs from the active tenant")
        if active.scope_mode == "strict" and any(owner not in active.owner_spaces for owner in owners):
            raise PermissionError("index owner differs from the active scope")
        if require_owner and not owners and active.scope_mode == "strict":
            raise ValueError("index search requires owner_space")
        return active
    if require_owner and not owners:
        raise ValueError("index search requires owner_space")
    return DBTenantScope(account, "strict" if owners else "system_worker", owners)


def bind_index_scope(conn, filters, *, require_owner=False):
    scope = index_scope(filters, require_owner=require_owner)
    PoolAdapterMixin.bind_scope(conn, scope)
    return scope


@contextmanager
def lexical_rebuild_scope(index, account_id, owner_space):
    with tenant_scope(index_scope({"account_id": account_id, "owner_space": owner_space})):
        rebuild_id = index.begin_rebuild()
        try:
            yield rebuild_id
        finally:
            index.abort_rebuild(rebuild_id)


def active_account(account_id=""):
    scope = current_tenant_scope()
    account = account_filter({"account_id": account_id or (scope.account_id if scope else "")})
    if scope is not None and scope.account_id != account:
        raise PermissionError("index account differs from the active tenant")
    return account
