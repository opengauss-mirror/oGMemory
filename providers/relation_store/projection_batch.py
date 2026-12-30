# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Coalesce graph jobs written by one extraction chunk on its owning session."""

from contextlib import contextmanager
from contextvars import ContextVar
from secrets import randbits

from fs.sql_adapter.session_mutation import SessionMutationBusyError

BATCH_SETTING = "app.graph_projection_batch_key"
_ACTIVE_BATCH = ContextVar("graph_projection_mutation_batch", default=None)


@contextmanager
def graph_projection_batch(guard):
    """Publish a unique batch lease until this chunk's canonical writes finish."""
    if guard is None:
        yield
        return
    active = _ACTIVE_BATCH.get()
    if active is not None and active[0] is guard:
        guard.check_active()
        yield
        return

    guard.ensure_owned()
    from fs.sql_adapter.dialect import resolve_sql_dialect
    dialect = getattr(guard, "sql_dialect", None) or resolve_sql_dialect(getattr(guard, "dialect", "postgresql"))
    batch_sql = dialect.active_graph_projection_batch_key_sql()
    key = randbits(63) or 1
    acquired = False
    previous = ""
    context_token = None
    try:
        with guard.raw.cursor() as cursor:
            guard.call(cursor.execute, f"SELECT {batch_sql}")
            saved_key = cursor.fetchone()[0]
            previous = str(saved_key) if saved_key is not None else ""
            acquired = bool(guard.call(dialect.try_session_lock, cursor, key))
            if not acquired:
                raise SessionMutationBusyError("graph projection batch identity is busy")
            if dialect.driver_name == "psycopg2":
                guard.call(cursor.execute, "SELECT set_config(%s, %s, false)", (BATCH_SETTING, str(key)))
            else:
                guard.call(cursor.execute, f"SET {batch_sql} = %s", (key,))
        guard.call(guard.raw.commit)
        context_token = _ACTIVE_BATCH.set((guard, key))
        yield
    finally:
        if context_token is not None:
            _ACTIVE_BATCH.reset(context_token)
        if acquired and not guard.poison_reason and not dialect.driver.is_closed(guard.raw):
            if guard.borrowed:
                guard.poison("graph batch ended with an active store transaction")
                guard.check_active()
            guard.call(guard.raw.rollback)
            with guard.raw.cursor() as cursor:
                if dialect.driver_name == "psycopg2":
                    guard.call(cursor.execute, "SELECT set_config(%s, %s, false)", (BATCH_SETTING, previous))
                else:
                    guard.call(cursor.execute, f"SET {batch_sql} = %s", (int(previous) if previous else None,))
                guard.call(dialect.release_session_lock, cursor, key)
            guard.call(guard.raw.commit)
