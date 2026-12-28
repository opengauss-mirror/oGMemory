"""Shared dedicated Agent reservations and recoverable registration."""

from __future__ import annotations

import json

import psycopg2

from core.models import Role
from memorybot.identity_models import IdentityCreate, IdentityUpdate
from memorybot.models import BotError, digest, jsonable, new_id
from memorybot.scheduling import as_utc
from server.auth import ResolvedIdentity


class BotIdentityService:
    def __init__(self, store, memory_service, validate_scope=None):
        self.store, self.memory = store, memory_service
        self.validate_scope = validate_scope

    def _user(self, ctx):
        self.memory.get_tenant_admin_service().require_active_account(
            ctx, ctx.account_id, admin_only=False
        )
        users = self.memory.get_key_manager().get_users(ctx.account_id)
        user = next((row for row in users if row["user_id"] == ctx.user_id
                     and row.get("status", "active") == "active"), None)
        if not user or not user.get("created_at"):
            raise BotError("PERMISSION_DENIED", "请选择有效的已注册用户", 403)
        return user

    @staticmethod
    def _generation(user):
        return as_utc(user["created_at"])

    def _context(self, ctx, row, user):
        role = Role.ADMIN if str(user.get("role", "user")).lower() == "admin" else Role.MEMBER
        return self.memory.build_context(
            {"accountId": ctx.account_id, "agentId": row["agent_id"], "sessionId": ctx.session_id},
            identity=ResolvedIdentity(
                role=role, account_id=ctx.account_id, user_id=ctx.user_id,
                registered_user=True, user_created_at=jsonable(self._generation(user)),
            ),
        )

    @staticmethod
    def _public(row):
        fields = ("binding_id", "account_id", "user_id", "user_created_at", "agent_id",
                  "is_default", "state", "revision", "default_scope", "display_name",
                  "description", "created_at", "updated_at")
        result = {key: row[key] for key in fields}
        result["blocking_reasons"] = [row["error"]] if row.get("error") else []
        if row["state"] == "provisioning":
            result["retry_after_seconds"] = 2
        return jsonable(result)

    @staticmethod
    def _lock(ctx, generation):
        return json.dumps(["memorybot.identity", ctx.account_id, ctx.user_id, jsonable(generation)])

    @staticmethod
    def _operation(generation, path="POST /api/v1/bot/identities"):
        return path + ":" + digest(jsonable(generation))

    @staticmethod
    def _replay(tx, operation, request_id, request_hash):
        prior = tx.get("bot_request", {"operation": operation, "request_id": request_id})
        if prior and prior["request_hash"] != request_hash:
            raise BotError("IDEMPOTENCY_CONFLICT", "请求标识已用于其他配置", 409)
        return prior

    @staticmethod
    def _remember(tx, operation, request_id, request_hash, status, body):
        tx.insert("bot_request", {
            "operation": operation, "request_id": request_id, "request_hash": request_hash,
            "response_status": status, "response_body": body,
        })

    def _require(self, tx, binding_id, generation):
        row = tx.get("bot_identity", {"binding_id": binding_id, "user_created_at": generation})
        if row is None:
            raise BotError("NOT_FOUND", "专用身份不存在或当前用户不可访问", 404)
        return row

    def list(self, ctx):
        generation = self._generation(self._user(ctx))
        with self.store.transaction(ctx.account_id, ctx.user_id) as tx:
            rows = tx.list("bot_identity", {"user_created_at": generation},
                           order_by="is_default DESC, created_at ASC, binding_id ASC", limit=1000)
        return {
            "items": [self._public(self._check_ready(ctx, row)) for row in rows],
            "default_binding_id": next((row["binding_id"] for row in rows if row["is_default"]), None),
        }

    def _check_ready(self, ctx, row):
        if row["state"] == "ready":
            try:
                self.memory.get_tenant_admin_service().get_memorybot_agent(
                    ctx, row["agent_id"], row["operation_id"]
                )
            except PermissionError as exc:
                row = {**row, "state": "action_required", "error": {
                    "code": "IDENTITY_REGISTRATION_CHANGED", "message": str(exc),
                    "action": {"type": "configure_identity", "label": "核对专用身份"},
                }}
        return row

    def _complete(self, ctx, row):
        if row["state"] == "ready":
            return self._check_ready(ctx, row)
        try:
            self.memory.get_tenant_admin_service().ensure_memorybot_agent(
                ctx, row["agent_id"], row["operation_id"], row["display_name"], row["description"],
                user_created_at=row["user_created_at"],
            )
            state, error = "ready", None
        except PermissionError as exc:
            state, error = "action_required", {
                "code": "IDENTITY_SETUP_REQUIRED", "message": str(exc),
                "action": {"type": "configure_identity", "label": "核对专用身份"},
            }
        except (OSError, RuntimeError, psycopg2.Error) as exc:
            state, error = "provisioning", {
                "code": "DEPENDENCY_UNAVAILABLE", "message": str(exc),
                "action": {"type": "retry_identity", "label": "继续注册"},
            }
        with self.store.transaction(ctx.account_id, ctx.user_id) as tx:
            current = tx.get("bot_identity", {"binding_id": row["binding_id"]}, for_update=True)
            if current["state"] != "ready":
                current = tx.update("bot_identity", {"binding_id": row["binding_id"]},
                                    {"state": state, "error": error})
        return self._check_ready(ctx, current)

    def get(self, ctx, binding_id):
        generation = self._generation(self._user(ctx))
        with self.store.transaction(ctx.account_id, ctx.user_id) as tx:
            row = self._require(tx, binding_id, generation)
        return self._public(self._complete(ctx, row))

    def ensure(self, ctx, data, request_id, actor=None):
        data = IdentityCreate.model_validate(data).model_dump()
        generation = self._generation(self._user(ctx))
        operation, request_hash = self._operation(generation), digest(data)
        operation_id = digest([ctx.account_id, ctx.user_id, jsonable(generation), request_id])
        with self.store.transaction(ctx.account_id, ctx.user_id) as tx:
            tx.advisory_lock(self._lock(ctx, generation))
            prior = self._replay(tx, operation, request_id, request_hash)
            if prior:
                row = self._require(tx, prior["response_body"]["binding_id"], generation)
            else:
                row = tx.get("bot_identity", {"operation_id": operation_id})
                if row and row["request_digest"] != request_hash:
                    raise BotError("IDEMPOTENCY_CONFLICT", "请求标识已用于其他配置", 409)
                if row is None and data["mode"] == "default":
                    row = tx.get("bot_identity", {"user_created_at": generation, "is_default": True})
                if row is None:
                    agent_id = new_id("mb")
                    actor = actor or ctx
                    owners = [f"agent:{agent_id}"]
                    if data["mode"] == "default":
                        owners.insert(0, f"user:{ctx.user_id}")
                    row = tx.insert("bot_identity", {
                        "binding_id": new_id("bi"), "user_created_at": generation,
                        "agent_id": agent_id, "is_default": data["mode"] == "default",
                        "state": "provisioning", "operation_id": operation_id,
                        "request_digest": request_hash,
                        "display_name": data["display_name"] or f"{ctx.user_id} 的 memoryBot"[:64],
                        "description": data["description"],
                        "default_scope": {"memory_scope": "authorized", "memory_owners": owners,
                                          "resource_ids": []},
                        "configured_by": {"account_id": actor.account_id, "user_id": actor.user_id,
                                          "role": str(getattr(actor.role, "value", actor.role)),
                                          "trace_id": actor.trace_id},
                    })
        row = self._complete(ctx, row)
        body = self._public(row)
        status = (201 if row["operation_id"] == operation_id else 200) if row["state"] == "ready" else 202
        if row["state"] == "ready":
            with self.store.transaction(ctx.account_id, ctx.user_id) as tx:
                tx.advisory_lock(self._lock(ctx, generation))
                prior = self._replay(tx, operation, request_id, request_hash)
                if prior:
                    status = prior["response_status"]
                else:
                    self._remember(tx, operation, request_id, request_hash, status, body)
        return status, body

    def update(self, ctx, binding_id, data, request_id):
        data = IdentityUpdate.model_validate(data).model_dump(exclude_none=True)
        user = self._user(ctx)
        generation = self._generation(user)
        operation = self._operation(generation, f"PATCH /api/v1/bot/identities/{binding_id}")
        request_hash = digest(data)
        with self.store.transaction(ctx.account_id, ctx.user_id) as tx:
            row = self._require(tx, binding_id, generation)
            prior = self._replay(tx, operation, request_id, request_hash)
        row = self._complete(ctx, row)
        if row["state"] != "ready":
            raise BotError("IDENTITY_SETUP_REQUIRED", "请先完成专用身份注册", 409,
                           {"identity": self._public(row)})
        if prior:
            return prior["response_status"], prior["response_body"]
        context = self._context(ctx, row, user)
        from memorybot.read_scope import validate_scope

        scope = validate_scope(context, data["default_scope"])
        if self.validate_scope is not None:
            self.validate_scope(context, scope)
        with self.store.transaction(ctx.account_id, ctx.user_id) as tx:
            tx.advisory_lock(self._lock(ctx, generation))
            prior = self._replay(tx, operation, request_id, request_hash)
            if prior:
                return prior["response_status"], prior["response_body"]
            row = self._require(tx, binding_id, generation)
            if row["revision"] != data["expected_revision"]:
                raise BotError("REVISION_CONFLICT", "专用身份配置已更新", 409,
                               {"current": self._public(row)})
            row = tx.update("bot_identity", {"binding_id": binding_id}, {
                "default_scope": scope, "revision": row["revision"] + 1,
            })
            body = self._public(row)
            self._remember(tx, operation, request_id, request_hash, 200, body)
            return 200, body
