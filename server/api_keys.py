# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""API key and users registry management for V1 control plane."""

from __future__ import annotations

import secrets
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime

from server.audit import IdentityAuditContext, identity_audit_kwargs
from server.control_plane_store import ControlPlaneStore


class APIKeyManager:
    def __init__(self, store: ControlPlaneStore):
        self._store = store

    def get_accounts(self, *, strict: bool = False) -> list[dict]:
        path = self._store.global_accounts_path()
        if strict:
            payload = self._store.read_json(path, {"accounts": {}}, strict=True)
            if not isinstance(payload, dict) or not isinstance(payload.get("accounts"), dict):
                raise ValueError("Invalid account registry: expected an accounts object")
            for account_id, meta in payload["accounts"].items():
                if not account_id.strip() or not isinstance(meta, dict):
                    raise ValueError("Invalid account registry entry")
                if meta.get("account_id", account_id) != account_id:
                    raise ValueError("Conflicting account ID in registry")
                if meta.get("status", "active") not in ("active", "suspended", "deleting"):
                    raise ValueError("Invalid account status in registry")
        else:
            payload = self._store.read_json(path, {"accounts": {}})
        accounts = payload.get("accounts", {})
        return [
            {"account_id": account_id, **meta}
            for account_id, meta in sorted(accounts.items())
        ]

    def get_account(self, account_id: str) -> dict | None:
        lookup = getattr(self._store, "get_account", None)
        if lookup is not None:
            return lookup(account_id)
        return next((row for row in self.get_accounts() if row["account_id"] == account_id), None)

    @staticmethod
    def _bind_audit(audit, target, action, status=None):
        if audit is None:
            return None
        ctx = IdentityAuditContext.coerce(audit)
        compatible = ctx.target in (None, target, "accounts" if target.startswith("account:") else "users")
        if status and ctx.action not in (None, action):
            compatible = compatible and (status, ctx.action) in (("active", "account_activated"), ("suspended", "account_suspended"))
            action = ctx.action if compatible else action
        return replace(ctx, action=action, target=target, details=ctx.details if compatible else None)

    def set_account_status(self, account_id: str, status: str, *, audit: IdentityAuditContext | dict | None = None) -> dict:
        if status not in {"active", "suspended", "deleting"}:
            raise ValueError("invalid account status")
        audit = self._bind_audit(audit, f"account:{account_id}", "account_status_changed", status)
        update = getattr(self._store, "set_account_status", None)
        if update is not None:
            return update(account_id, status, **identity_audit_kwargs(self._store, audit))
        with self.identity_mutation():
            path = self._store.global_accounts_path()
            payload = self._store.read_json(path, {"accounts": {}})
            account = payload["accounts"].get(account_id)
            if account is None:
                raise FileNotFoundError("account not found")
            if account.get("status", "active") == "deleting" and status != "deleting":
                raise ValueError("account deletion is in progress")
            if account.get("status", "active") != status:
                account.update(status=status, authz_rev=account.get("authz_rev", 1) + 1)
                self._write_registry(path, payload, audit)
            return {"account_id": account_id, **account}

    def create_account(self, account_id: str, admin_user_id: str, *, audit: IdentityAuditContext | dict | None = None) -> str:
        audit = self._bind_audit(audit, f"account:{account_id}", "account_created")
        create = getattr(self._store, "create_account_with_admin", None)
        if create is not None:
            key = secrets.token_hex(16)
            create(account_id, admin_user_id, key, **identity_audit_kwargs(self._store, audit))
            return key
        with self.identity_mutation():
            path = self._store.global_accounts_path()
            payload = self._store.read_json(path, {"accounts": {}})
            accounts = payload.setdefault("accounts", {})
            if account_id in accounts:
                raise ValueError(f"account already exists: {account_id}")
            accounts[account_id] = {"created_at": datetime.now(UTC).isoformat(), "status": "active"}
            key = self.register_user(account_id, admin_user_id, "admin")
            try:
                self._write_registry(path, payload, audit)
            except Exception:
                self.delete_user(account_id, admin_user_id)
                raise
            return key

    def get_users(self, account_id: str) -> list[dict]:
        payload = self._store.read_json(self._store.users_path(account_id), {"users": {}})
        users = payload.get("users", {})
        return [
            {"user_id": user_id, **meta}
            for user_id, meta in sorted(users.items())
            if meta.get("status", "active") == "active"
        ]

    def _write_registry(self, path, payload, audit):
        if self._store.write_json(path, payload, **identity_audit_kwargs(self._store, audit)) is False:
            raise ValueError("Registry write conflict: refresh and retry")
    def register_user(self, account_id: str, user_id: str, role: str = "user", *, audit: IdentityAuditContext | dict | None = None) -> str:
        key = secrets.token_hex(16)
        path = self._store.users_path(account_id)
        with self.identity_mutation(account_id):
            payload = self._store.read_json(path, {"users": {}})
            users = payload.setdefault("users", {})
            if user_id in users:
                raise ValueError(f"user already exists: {user_id}")
            users[user_id] = {
                "role": role,
                "key": key,
                "created_at": datetime.now(UTC).isoformat(),
                "status": "active",
            }
            audit = self._bind_audit(audit, f"user:{user_id}", "user_created")
            self._write_registry(path, payload, audit)
        return key

    def delete_user(self, account_id: str, user_id: str, *, preserve_admin=False, audit: IdentityAuditContext | dict | None = None) -> bool:
        return self._update_user(account_id, user_id, None, preserve_admin=preserve_admin, audit=audit)

    def set_role(self, account_id: str, user_id: str, role: str, *, preserve_admin=False, audit: IdentityAuditContext | dict | None = None) -> bool:
        return self._update_user(account_id, user_id, {"role": role}, preserve_admin=preserve_admin, audit=audit)

    def get_member_key(self, account_id: str, user_id: str) -> str | None:
        lookup = getattr(self._store, "get_member_key", None)
        if lookup is not None:
            return lookup(account_id, user_id)
        payload = self._store.read_json(self._store.users_path(account_id), {"users": {}})
        user = payload["users"].get(user_id, {})
        if user.get("status", "active") == "active" and user.get("role", "").lower() in ("user", "member"):
            return user.get("key")
        return None

    def rotate_key(self, account_id: str, user_id: str, *, audit: IdentityAuditContext | dict | None = None) -> str | None:
        key = secrets.token_hex(16)
        return key if self._update_user(account_id, user_id, {"key": key}, audit=audit) else None

    def identity_mutation(self, account_id: str | None = None):
        return nullcontext() if hasattr(self._store, "create_account_with_admin") else self._store.identity_mutation(account_id)

    def _update_user(self, account_id, user_id, changes, *, preserve_admin=False, audit: IdentityAuditContext | dict | None = None):
        path = self._store.users_path(account_id)
        with self.identity_mutation(account_id):
            if changes is None and preserve_admin:
                agents = self._store.read_json(self._store.agents_path(account_id), {"agents": {}})
                if any(agent.get("owner_user_id") == user_id for agent in agents["agents"].values()):
                    raise ValueError("Reassign the user's Agents before removing this user")
            payload = self._store.read_json(path, {"users": {}})
            users = payload["users"]
            user = users.get(user_id)
            if user is None or user.get("status", "active") != "active":
                return False
            if changes and "role" in changes:
                changes["role"] = changes["role"] or "user"
            if audit is None and changes == {"role": user.get("role")}:
                return True
            removes_admin = changes is None or changes.get("role", "admin") != "admin"
            guard_admin = preserve_admin and removes_admin
            sql_store = hasattr(self._store, "create_account_with_admin")
            if guard_admin and not sql_store and user["role"] == "admin" and not any(
                name != user_id and row["role"] == "admin" and row.get("status", "active") == "active"
                for name, row in users.items()
            ):
                raise ValueError("Keep at least one tenant administrator")
            if changes is None:
                if preserve_admin and not sql_store:
                    user.update(status="deleted", key="revoked")
                else:
                    del users[user_id]
            else:
                user.update(changes)
            action = "user_deleted" if changes is None else "role_changed" if "role" in changes else "user_key_rotated"
            kwargs = identity_audit_kwargs(self._store, self._bind_audit(audit, f"user:{user_id}", action))
            if sql_store:
                kwargs["preserve_admin"] = guard_admin
            return self._store.write_json(path, payload, **kwargs) is not False

    def resolve_user_key(
        self, api_key: str, account_hint: str | None = None, *, include_generation: bool = False
    ) -> dict | None:
        lookup = getattr(self._store, "resolve_user_key", None)
        if lookup is not None:
            if include_generation:
                return lookup(api_key, account_hint, include_generation=True)
            return lookup(api_key, account_hint)
        for account in self.get_accounts():
            account_id = account["account_id"]
            if account.get("status", "active") != "active" or (account_hint and account_hint != account_id):
                continue
            payload = self._store.read_json(self._store.users_path(account_id), {"users": {}})
            for user_id, meta in payload.get("users", {}).items():
                if meta.get("status", "active") != "active":
                    continue
                if meta.get("key") == api_key:
                    identity = {
                        "account_id": account_id,
                        "user_id": user_id,
                        "role": meta.get("role", "user"),
                    }
                    if include_generation:
                        identity["created_at"] = meta.get("created_at")
                    return identity
        return None
