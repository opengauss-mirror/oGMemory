"""Resolve the operator separately from the registered user executing a Bot request."""

from __future__ import annotations

import hashlib
import hmac
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime

from core.models import RequestContext, Role
from memorybot.models import BotError
from memorybot.scheduling import as_utc

request_authorization: ContextVar[dict | None] = ContextVar("memorybot_authorization", default=None)


@dataclass(frozen=True)
class RequestIdentity:
    actor: dict
    context: RequestContext | None
    authorization: dict


def generation(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value.isoformat() if value is not None else None


def same_generation(current, expected):
    """Compare registration instants without changing stored authorization snapshots."""
    if not isinstance(current, (datetime, str)) or not isinstance(expected, (datetime, str)):
        return False
    try:
        return as_utc(current) == as_utc(expected)
    except (ValueError, OverflowError):
        return False


def _fingerprint(key):
    return hashlib.sha256(key.encode()).hexdigest()


def _user(memory, account_id, user_id):
    record = next((row for row in memory.get_key_manager().get_users(account_id)
                   if row["user_id"] == user_id), None)
    if not record or not record.get("key") or record.get("status", "active") != "active":
        raise BotError("PERMISSION_DENIED", "执行用户当前不可用，请重新配置会话身份", 403)
    return record


def _actor_context(identity):
    return RequestContext(identity.account_id or "", identity.user_id or "", "", "", "memorybot-identity",
                          role=identity.role)


def resolve_request_identity(memory, headers, *, agent_id="", session_id="memorybot"):
    auth = memory.get_auth_service()
    if not auth.role_control_active():
        raise BotError("DEPENDENCY_UNAVAILABLE", "请先启用用户 API Key 鉴权", 503)
    normalized = {str(k).lower(): str(v) for k, v in headers.items()}
    key = auth.extract_api_key(normalized)
    bearer = normalized.get("authorization", "")
    if normalized.get("x-api-key") and bearer.lower().startswith("bearer "):
        if normalized["x-api-key"] != bearer[7:].strip():
            raise BotError("UNAUTHENTICATED", "凭据不一致", 401)
    identity = auth.resolve_identity(dict(headers), include_user_generation=True)
    if identity is None:
        raise BotError("UNAUTHENTICATED", "需要用户 API Key", 401)
    actor = {"account_id": identity.account_id, "user_id": identity.user_id,
             "role": identity.role.value, "registered_user": identity.registered_user}
    account = normalized.get("x-bot-account-id") or identity.account_id or ""
    user = normalized.get("x-bot-user-id") or (identity.user_id if identity.registered_user else "")
    if not user:
        return RequestIdentity(actor, None, {})
    if len(account) > 128 or len(user) > 128:
        raise BotError("INVALID_ARGUMENT", "租户和用户标识最长128字符")
    delegated = not identity.registered_user or (account, user) != (identity.account_id, identity.user_id)
    memory.get_tenant_admin_service().require_active_account(
        _actor_context(identity), account, admin_only=delegated
    )
    record = _user(memory, account, user)
    effective = auth.resolve_identity(
        {"X-API-Key": record["key"], "X-Account-ID": account}, include_user_generation=True
    )
    if effective is None or not effective.registered_user or (effective.account_id, effective.user_id) != (account, user):
        raise BotError("PERMISSION_DENIED", "执行凭据归属无法确认，请检查用户配置", 403)
    context = memory.build_context({"agentId": agent_id, "sessionId": session_id}, identity=effective)
    kind = "registered_user" if identity.registered_user else "root" if identity.role == Role.ROOT else "account_admin"
    actor_ref = {"kind": kind, "account_id": identity.account_id, "user_id": identity.user_id,
                 "delegated": delegated}
    if identity.registered_user:
        actor_ref["created_at"] = generation(identity.user_created_at)
    else:
        actor_ref["credential_fingerprint"] = _fingerprint(key)
    authorization = {"actor": actor, "actor_ref": actor_ref,
                     "target_user_created_at": generation(record.get("created_at"))}
    return RequestIdentity(actor, context, authorization)


def validate_task_authorization(memory, task):
    """Recheck a queued request against the operator and target's current identities."""
    frozen = task.get("accepted_authz") or {}
    expected = frozen.get("target_user_created_at")
    if expected:
        record = _user(memory, task["account_id"], task["user_id"])
        if not same_generation(record.get("created_at"), expected):
            raise BotError("PERMISSION_DENIED", "执行用户已重新创建，请重新配置会话身份", 403)
    ref = frozen.get("actor_ref")
    if not ref:
        return
    kind = ref["kind"]
    if kind == "registered_user":
        actor = _user(memory, ref["account_id"], ref["user_id"])
        valid = same_generation(actor.get("created_at"), ref.get("created_at"))
        if ref.get("delegated"):
            valid = valid and actor.get("role", "").lower() == "admin" and ref["account_id"] == task["account_id"]
    else:
        cfg = memory._cfg
        if kind == "root":
            keys = [cfg.root_api_key] if cfg.root_api_key else []
        elif kind == "account_admin" and ref["account_id"] == task["account_id"]:
            keys = [entry.split(":", 1)[1] if ":" in entry else entry
                    for entry in cfg.admin_api_keys
                    if (entry.split(":", 1)[0] if ":" in entry else cfg.account_id) == task["account_id"]]
        else:
            keys = []
        valid = any(hmac.compare_digest(_fingerprint(key), ref.get("credential_fingerprint", "")) for key in keys)
    if not valid:
        raise BotError("PERMISSION_DENIED", "会话配置者的授权已变化，请重新配置执行身份", 403)
