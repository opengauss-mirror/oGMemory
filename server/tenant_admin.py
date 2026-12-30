# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Minimal control-plane service for V1 multi-tenant operations."""

from __future__ import annotations

import re
from dataclasses import asdict, replace
from datetime import UTC, datetime
from itertools import islice

from core.agent_visibility import agent_readers, shared_agent_ids
from core.authorization import can_administer_account
from core.models import RequestContext, Role
from server.api_keys import APIKeyManager
from server.audit import (
    AuditService,
    IdentityAuditContext,
    identity_audit_kwargs,
    supports_identity_audit,
)
from server.control_plane_store import ControlPlaneStore


class TenantAdminService:
    def __init__(self, key_manager: APIKeyManager, store: ControlPlaneStore, audit: AuditService,
                 *, checkpoint_sessions=None, discard_sessions=None):
        self._key_manager = key_manager
        self._store = store
        self._audit = audit
        self._checkpoint_sessions = checkpoint_sessions
        self._discard_sessions = discard_sessions

    def list_accounts(self, ctx: RequestContext, *, limit=None, after="", q="") -> dict:
        self._require_root(ctx)
        read_page = getattr(self._store, "list_accounts_page", None)
        if limit is not None and read_page is not None:
            return self._page("accounts", "account_id", read_page(limit, after, q), limit)
        page = self._filter_page("accounts", "account_id", self._key_manager.get_accounts(), limit, after, q)
        for row in page["accounts"]:
            row["user_count"] = len(self._key_manager.get_users(row["account_id"]))
        return page

    def create_account(self, ctx: RequestContext, account_id: str, admin_user_id: str) -> dict:
        self._require_root(ctx)
        self._validate_id(account_id, "account_id")
        self._validate_id(admin_user_id, "admin_user_id")
        audit = self._mutation_audit(ctx, "account_created", f"account:{account_id}", admin_user_id=admin_user_id)
        if supports_identity_audit(self._store):
            key = self._key_manager.create_account(account_id, admin_user_id, audit=audit)
        else:
            key = self._key_manager.create_account(account_id, admin_user_id)
            self._record_fallback(account_id, audit)
        return {"account_id": account_id, "user_id": admin_user_id, "user_key": key, "role": "ADMIN"}

    def get_account(self, ctx: RequestContext, account_id: str) -> dict:
        self._require_account_admin(ctx, account_id)
        account = self._key_manager.get_account(account_id)
        if account is None:
            raise FileNotFoundError("account not found")
        users = self._key_manager.get_users(account_id)
        return {
            "account_id": account_id,
            "user_count": len(users),
            "status": account.get("status", "active"),
            "authz_rev": account.get("authz_rev", 1),
        }

    @staticmethod
    def _mutation_audit(ctx, action, target, **details):
        return IdentityAuditContext(actor=ctx.user_id, trace_id=ctx.trace_id, action=action, target=target, details=details)

    def _record_fallback(self, account_id, audit: IdentityAuditContext, found=True):
        if not found or not supports_identity_audit(self._store):
            audit = audit if found else replace(audit, result="not_found")
            self._audit.record(account_id, **asdict(audit))

    def suspend_account(self, ctx: RequestContext, account_id: str) -> dict:
        self._require_root(ctx)
        self._validate_id(account_id, "account_id")
        current = self._key_manager.get_account(account_id)
        if self._checkpoint_sessions is not None and current and current.get("status", "active") == "active":
            self._checkpoint_sessions(account_id)
        audit = self._mutation_audit(ctx, "account_suspended", f"account:{account_id}")
        account = self._key_manager.set_account_status(account_id, "suspended", audit=audit)
        if self._discard_sessions is not None:
            self._discard_sessions(account_id)
        audit = replace(audit, details={"authz_rev": account.get("authz_rev", 1)})
        self._record_fallback(account_id, audit)
        return {"account_id": account_id, "status": "suspended",
                "authz_rev": account.get("authz_rev", 1)}

    def require_active_account(
        self, ctx: RequestContext, account_id: str, *, admin_only: bool = True
    ) -> None:
        if admin_only:
            self._require_account_admin(ctx, account_id)
        elif self._normalize_role(ctx.role) != Role.ROOT and ctx.account_id != account_id:
            raise PermissionError("account access denied")
        account = self._key_manager.get_account(account_id)
        if account is None:
            raise FileNotFoundError("account not found")
        if account.get("status", "active") != "active":
            raise PermissionError("account is inactive")

    def create_user(self, ctx: RequestContext, account_id: str, user_id: str, role: str = "user") -> dict:
        self._require_account_admin(ctx, account_id)
        if not self._account_exists(account_id):
            raise ValueError(f"account not found: {account_id}")
        self._validate_id(user_id, "user_id")
        stored_role = self._storage_role_name(role)
        audit = IdentityAuditContext(
            actor=ctx.user_id,
            target=f"user:{user_id}",
            action="user_created",
            result="success",
            trace_id=ctx.trace_id,
            details={"role": self._public_role_name(stored_role)},
        )
        key = self._key_manager.register_user(account_id, user_id, stored_role, audit=audit)
        self._record_fallback(account_id, audit)
        return {
            "account_id": account_id,
            "user_id": user_id,
            "user_key": key,
            "role": self._public_role_name(stored_role),
        }

    def list_users(self, ctx: RequestContext, account_id: str, *, limit=None, after="", q="") -> dict:
        self._require_account_admin(ctx, account_id)
        read_page = getattr(self._store, "list_identity_page", None)
        if limit is not None and read_page is not None:
            return self._page("users", "user_id", read_page("users", account_id, limit, after, q), limit)
        users = [
            {field: user[field] for field in ("user_id", "role", "status", "created_at") if field in user}
            for user in self._key_manager.get_users(account_id)
        ]
        return self._filter_page("users", "user_id", users, limit, after, q)

    def delete_user(self, ctx: RequestContext, account_id: str, user_id: str) -> dict:
        self._require_account_admin(ctx, account_id)
        self._validate_target_id(user_id, "user_id")
        audit = IdentityAuditContext(
            actor=ctx.user_id,
            target=f"user:{user_id}",
            action="user_deleted",
            details={},
            trace_id=ctx.trace_id,
        )
        deleted = self._key_manager.delete_user(account_id, user_id, preserve_admin=True, audit=audit)
        self._record_fallback(account_id, audit, deleted)
        return {"deleted": deleted}

    def list_roles(self, ctx: RequestContext, account_id: str) -> dict:
        self._require_account_admin(ctx, account_id)
        users = self._key_manager.get_users(account_id)
        return {
            "roles": [
                {"user_id": row["user_id"], "role": self._public_role_name(row.get("role", "user"))}
                for row in users
            ]
        }

    def set_role(self, ctx: RequestContext, account_id: str, user_id: str, role: str) -> dict:
        self._require_account_admin(ctx, account_id)
        self._validate_target_id(user_id, "user_id")
        stored_role = self._storage_role_name(role)
        audit = IdentityAuditContext(
            actor=ctx.user_id,
            target=f"user:{user_id}",
            action="role_changed",
            trace_id=ctx.trace_id,
            details={"role": self._public_role_name(stored_role)},
        )
        ok = self._key_manager.set_role(account_id, user_id, stored_role, preserve_admin=True, audit=audit)
        self._record_fallback(account_id, audit, ok)
        return {"updated": ok, "role": self._public_role_name(stored_role)}

    def reveal_member_key(self, ctx: RequestContext, account_id: str, user_id: str) -> dict:
        self._require_account_admin(ctx, account_id)
        key = self._key_manager.get_member_key(account_id, user_id)
        if not key:
            raise FileNotFoundError("Active member key not found")
        self._audit.record(
            account_id, actor=ctx.user_id, target=f"user:{user_id}", action="user_key_revealed",
            result="success", trace_id=ctx.trace_id,
        )
        return {"account_id": account_id, "user_id": user_id, "user_key": key}

    def rotate_user_key(self, ctx: RequestContext, account_id: str, user_id: str) -> dict:
        self._require_account_admin(ctx, account_id)
        self._validate_target_id(user_id, "user_id")
        audit = self._mutation_audit(ctx, "user_key_rotated", f"user:{user_id}")
        key = self._key_manager.rotate_key(account_id, user_id, audit=audit)
        if key is None:
            self._record_fallback(account_id, audit, found=False)
            raise FileNotFoundError("user not found")
        self._record_fallback(account_id, audit)
        return {"account_id": account_id, "user_id": user_id, "user_key": key}

    def list_agents(
        self, ctx: RequestContext, account_id: str, *, limit=None, after="", q="", owner_user_id=None,
    ) -> dict:
        self._require_account_admin(ctx, account_id)
        read_page = getattr(self._store, "list_identity_page", None)
        if limit is not None and read_page is not None:
            rows = read_page("agents", account_id, limit, after, q, owner_user_id=owner_user_id)
            return self._page("agents", "agent_id", rows, limit)
        payload = self._store.read_json(self._store.agents_path(account_id), {"agents": {}})
        agents = [
            {"agent_id": agent_id, **meta}
            for agent_id, meta in sorted(payload.get("agents", {}).items())
            if owner_user_id is None or meta.get("owner_user_id") == owner_user_id
        ]
        return self._filter_page("agents", "agent_id", agents, limit, after, q)

    @staticmethod
    def _page(resource, id_field, rows, limit):
        return {resource: rows[:limit], "next_after": rows[limit - 1][id_field] if len(rows) > limit else None}

    def _filter_page(self, resource, id_field, rows, limit, after, q):
        if limit is None:
            return {resource: rows}
        matches = (
            row for row in rows
            if row[id_field] > after and q.lower() in row[id_field].lower()
        )
        return self._page(resource, id_field, list(islice(matches, limit + 1)), limit)

    def create_agent(self, ctx: RequestContext, account_id: str, agent_id: str, owner_user_id: str | None = None) -> dict:
        self._require_account_admin(ctx, account_id)
        self._validate_id(agent_id, "agent_id")
        if not self._account_exists(account_id):
            raise ValueError(f"account not found: {account_id}")
        owner_user_id = "" if owner_user_id is None else owner_user_id
        with self._key_manager.identity_mutation(account_id):
            if (owners := self._owner_generations(account_id, owner_user_id)) is None:
                raise ValueError(f"owner user not found: {owner_user_id}")
            path = self._store.agents_path(account_id)
            payload = self._store.read_json(path, {"agents": {}})
            if owners:
                payload._owner_gens = owners
            payload.setdefault("agents", {})
            if agent_id in payload["agents"]:
                raise ValueError(f"agent already exists: {agent_id}")
            now = datetime.now(UTC).isoformat()
            payload["agents"][agent_id] = {
                "owner_user_id": owner_user_id,
                "created_at": now,
            }
            audit = self._mutation_audit(ctx, "agent_created", f"agent:{agent_id}", owner_user_id=owner_user_id)
            if self._store.write_json(path, payload, **identity_audit_kwargs(self._store, audit)) is False:
                raise ValueError(f"Agent creation conflict: {agent_id}")
        self._record_fallback(account_id, audit)
        return {"agent_id": agent_id, "owner_user_id": owner_user_id, "created_at": payload["agents"][agent_id]["created_at"]}

    def ensure_memorybot_agent(
        self, ctx: RequestContext, agent_id: str, operation_id: str,
        display_name: str = "", description: str = "", *, user_created_at,
    ) -> dict:
        """Provision the caller's dedicated Agent using its persisted reservation."""
        self._validate_id(agent_id, "agent_id")
        self._validate_id(operation_id, "operation_id")
        if len(display_name) > 64 or len(description) > 240:
            raise ValueError("dedicated Agent name or description exceeds its limit")
        register = getattr(self._store, "ensure_memorybot_agent", None)
        if register is not None:
            result = register(
                ctx.account_id, ctx.user_id, user_created_at, agent_id,
                operation_id, display_name, description,
            )
        else:
            with self._key_manager.identity_mutation(ctx.account_id):
                self.require_active_account(ctx, ctx.account_id, admin_only=False)
                user = next((row for row in self._key_manager.get_users(ctx.account_id)
                             if row["user_id"] == ctx.user_id), None)
                expected = datetime.fromisoformat(str(user_created_at).replace("Z", "+00:00"))
                if not user or datetime.fromisoformat(user["created_at"].replace("Z", "+00:00")) != expected:
                    raise PermissionError("user identity has changed")
                path = self._store.agents_path(ctx.account_id)
                payload = self._store.read_json(path, {"agents": {}})
                agents = payload.setdefault("agents", {})
                meta = agents.get(agent_id)
                if meta is not None:
                    if (meta.get("owner_user_id"), meta.get("purpose"),
                        meta.get("provisioning_operation_id"), meta.get("status", "active")) != (
                            ctx.user_id, "memorybot", operation_id, "active"
                        ):
                        raise PermissionError("dedicated Agent registration differs from its reservation")
                else:
                    meta = {
                        "owner_user_id": ctx.user_id, "purpose": "memorybot",
                        "provisioning_operation_id": operation_id,
                        "display_name": display_name, "description": description,
                        "created_at": datetime.now(UTC).isoformat(), "status": "active",
                    }
                    agents[agent_id] = meta
                    if self._store.write_json(path, payload) is False:
                        raise ValueError(f"Agent creation conflict: {agent_id}")
                result = {"agent_id": agent_id, **meta}
        self._audit.record(
            ctx.account_id, actor=ctx.user_id, target=f"agent:{agent_id}",
            action="memorybot_agent_ensured", result="success", trace_id=ctx.trace_id,
            details={"owner_user_id": ctx.user_id, "provisioning_operation_id": operation_id},
        )
        return result

    def get_memorybot_agent(self, ctx: RequestContext, agent_id: str, operation_id: str) -> dict:
        payload = self._store.read_json(self._store.agents_path(ctx.account_id), {"agents": {}})
        meta = payload.get("agents", {}).get(agent_id)
        if not meta or (
            meta.get("owner_user_id"), meta.get("purpose"),
            meta.get("provisioning_operation_id"), meta.get("status", "active")
        ) != (ctx.user_id, "memorybot", operation_id, "active"):
            raise PermissionError("dedicated Agent registration differs from its reservation")
        return {"agent_id": agent_id, **meta}

    def get_agent(self, ctx: RequestContext, account_id: str, agent_id: str) -> dict:
        self._require_account_admin(ctx, account_id)
        payload = self._store.read_json(self._store.agents_path(account_id), {"agents": {}})
        meta = payload.get("agents", {}).get(agent_id)
        if meta is None:
            return {"error": "not_found"}
        return {"agent_id": agent_id, **meta}

    def update_agent(self, ctx: RequestContext, account_id: str, agent_id: str, owner_user_id: str | None = None) -> dict:
        self._require_account_admin(ctx, account_id)
        self._validate_target_id(agent_id, "agent_id")
        with self._key_manager.identity_mutation(account_id):
            if (owners := self._owner_generations(account_id, owner_user_id)) is None:
                raise ValueError(f"owner user not found: {owner_user_id}")
            path = self._store.agents_path(account_id)
            payload = self._store.read_json(path, {"agents": {}})
            if owners:
                payload._owner_gens = owners
            payload.setdefault("agents", {})
            if agent_id not in payload["agents"]:
                audit = self._mutation_audit(ctx, "agent_updated", f"agent:{agent_id}", owner_user_id=owner_user_id)
                self._record_fallback(account_id, audit, found=False)
                raise FileNotFoundError(f"agent not found: {agent_id}")
            meta = payload["agents"][agent_id]
            if owner_user_id is not None:
                meta["owner_user_id"] = owner_user_id
            audit = self._mutation_audit(ctx, "agent_updated", f"agent:{agent_id}", owner_user_id=meta.get("owner_user_id"))
            if self._store.write_json(path, payload, **identity_audit_kwargs(self._store, audit)) is False:
                self._record_fallback(account_id, audit, found=False)
                raise FileNotFoundError(f"agent not found: {agent_id}")
        self._record_fallback(account_id, audit)
        return {"agent_id": agent_id, **meta}

    def get_agent_sharing_config(self, ctx: RequestContext, cfg) -> dict:
        self._require_admin_or_root(ctx)
        return {
            "role_control_enabled": cfg.role_control_enabled,
            "agent_shared_mode": cfg.agent_shared_mode,
            "agent_shared_list": cfg.agent_shared_list,
        }

    def list_audit_logs(self, ctx: RequestContext, account_id: str) -> dict:
        self._require_account_admin(ctx, account_id)
        return {"audit_logs": self._audit.list_logs(account_id)}

    def get_audit_log(self, ctx: RequestContext, account_id: str, log_id: str) -> dict:
        self._require_account_admin(ctx, account_id)
        entry = self._audit.get_log(account_id, log_id)
        return entry or {"error": "not_found"}

    def get_agent_owner(self, account_id: str, agent_id: str) -> str | None:
        payload = self._store.read_json(self._store.agents_path(account_id), {"agents": {}})
        return payload.get("agents", {}).get(agent_id, {}).get("owner_user_id") or None

    def list_visible_agent_ids(self, account_id: str, user_id: str, cfg) -> list[str]:
        payload = self._store.read_json(self._store.agents_path(account_id), {"agents": {}})
        users = frozenset({user_id})
        shared = shared_agent_ids(cfg)
        return [
            agent_id for agent_id, meta in sorted(payload.get("agents", {}).items())
            if agent_readers(users, agent_id, meta.get("owner_user_id"), shared)
        ]

    @staticmethod
    def is_agent_shared(cfg, agent_id: str) -> bool:
        return agent_id in shared_agent_ids(cfg)

    def _require_root(self, ctx: RequestContext) -> None:
        if self._normalize_role(ctx.role) != Role.ROOT:
            raise PermissionError("ROOT required")

    def _require_admin_or_root(self, ctx: RequestContext) -> None:
        role = self._normalize_role(ctx.role)
        if role not in (Role.ROOT, Role.ADMIN):
            raise PermissionError("ADMIN required")

    def _require_account_admin(self, ctx: RequestContext, account_id: str) -> None:
        if not can_administer_account(ctx, account_id):
            raise PermissionError("ADMIN for account required")

    @staticmethod
    def _normalize_role(role: Role | str) -> Role:
        if isinstance(role, Role):
            return role
        return Role(role)

    def _account_exists(self, account_id: str) -> bool:
        return any(row["account_id"] == account_id for row in self._key_manager.get_accounts())

    def _owner_generations(self, account_id, owner):
        if owner in (None, ""):
            return {}
        users = self._store.read_json(self._store.users_path(account_id), {"users": {}})
        if owner in (rows := users.get("users", {})) and rows[owner].get("status", "active") == "active":
            return {owner: snapshot[2][owner]} if (snapshot := getattr(users, "_snapshot", None)) else {}

    @staticmethod
    def _public_role_name(role: str) -> str:
        normalized = str(role).strip()
        if normalized == "admin":
            return "ADMIN"
        if normalized in ("user", "MEMBER", "member"):
            return "MEMBER"
        return normalized

    @staticmethod
    def _validate_target_id(value: str, name: str) -> None:
        if not isinstance(value, str) or not 1 <= len(value) <= 250 or "\x00" in value:
            raise ValueError(f"{name} must be 1 to 250 characters without NUL")

    @staticmethod
    def _validate_id(value: str, name: str) -> None:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
            raise ValueError(f"{name} must be 1–128 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit")

    @staticmethod
    def _storage_role_name(role: str) -> str:
        normalized = str(role).strip().lower()
        if normalized == "admin":
            return "admin"
        if normalized in ("member", "user"):
            return "user"
        raise ValueError("role must be ADMIN or MEMBER")
