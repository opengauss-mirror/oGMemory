"""Share live account fences with nested SQL transactions."""

import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

_HELD = ContextVar("sql_account_fences", default=())


@dataclass
class _Fence:
    connection: Any
    account_id: str
    thread_id: int
    active: bool = True


def _database(conn):
    values = conn.get_dsn_parameters()
    return tuple(values.get(key, "") for key in ("host", "hostaddr", "port", "dbname"))


@contextmanager
def account_fence_scope(conn, account_id):
    if account_fence_held(conn, account_id):
        yield
        return
    lease = _Fence(conn, account_id, threading.get_ident())
    token = _HELD.set((*_HELD.get(), lease))
    try:
        yield
    finally:
        lease.active = False
        _HELD.reset(token)


def account_fence_held(conn, account_id):
    for fence in _HELD.get():
        if (
            fence.active
            and fence.account_id == account_id
            and fence.thread_id == threading.get_ident()
        ):
            if fence.connection.closed:
                raise RuntimeError("account fence connection was lost")
            if _database(fence.connection) == _database(conn):
                return True
    return False


class AccountFenceBusyError(BlockingIOError):
    """A lifecycle operation has priority over a new tenant transaction."""


class InactiveAccountError(PermissionError):
    """The account no longer admits ordinary transactions."""


def try_session_account_fence(conn, cur, account_id):
    from core.tenant_scope import account_fence_key

    if account_fence_held(conn, account_id):
        return True
    cur.execute("SELECT pg_try_advisory_lock_shared(%s)", (account_fence_key(account_id),))
    return bool(cur.fetchone()[0])


def lock_active_account(conn, cur, account_id, *, wait):
    from psycopg2.errors import InvalidAuthorizationSpecification

    from core.tenant_scope import account_fence_key

    if not account_fence_held(conn, account_id):
        key = account_fence_key(account_id)
        if wait:
            cur.execute("SELECT pg_advisory_xact_lock_shared(%s)", (key,))
        else:
            cur.execute("SELECT pg_try_advisory_xact_lock_shared(%s)", (key,))
            if not cur.fetchone()[0]:
                raise AccountFenceBusyError("Tenant lifecycle operation in progress")
    try:
        cur.execute("""DO $$ DECLARE permitted BOOLEAN; BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_class relation
                WHERE relation.relname='cp_accounts'
                  AND pg_catalog.pg_table_is_visible(relation.oid)) THEN
                EXECUTE 'SELECT COALESCE((SELECT status = ''active'' FROM cp_accounts WHERE account_id=$1), true)'
                    INTO permitted USING current_setting('app.account_id');
                IF permitted IS FALSE THEN
                    RAISE EXCEPTION 'Tenant account is inactive' USING ERRCODE = '28000';
                END IF;
            END IF;
        END $$""")
    except InvalidAuthorizationSpecification as exc:
        raise InactiveAccountError("Tenant account is inactive") from exc
