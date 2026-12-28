"""Shared transaction lock for team tasks and identity changes."""

from __future__ import annotations

import hashlib

from fs.sql_adapter.dialect import SQLDialect, resolve_sql_dialect


def lock_space_account(cur, account_id, *, dialect: str | SQLDialect | None = None):
    digest = hashlib.sha256(f"shared-space:{account_id}".encode()).digest()
    key = int.from_bytes(digest[:8], "big", signed=True)
    resolve_sql_dialect(dialect).acquire_xact_lock(cur, key)
