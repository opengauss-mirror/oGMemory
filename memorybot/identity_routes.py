"""HTTP setup, source selection and effective conversation context."""

from __future__ import annotations

from dataclasses import replace

from flask import g, request
from pydantic import Field

from core.errors import NodeNotFoundError
from memorybot.identity_models import IdentityCreate, IdentityUpdate
from memorybot.knowledge_sources import read_template_source
from memorybot.models import BotError, Contract, Scope
from memorybot.read_scope import memory_owners, native_owner_spaces
from memorybot.service import parsed_mime_type
from memorybot.templates import TemplateRegistry


class ContextPreview(Contract):
    binding_id: str | None = Field(default=None, max_length=64)
    session_id: str | None = Field(default=None, max_length=64)
    scope: Scope | None = None
    input: dict = Field(default_factory=dict)


def require_execution_user():
    if g.bot_ctx is None:
        raise BotError("IDENTITY_SETUP_REQUIRED", "请选择会话所属租户和执行用户", 409)
    return g.bot_ctx


def _reason(code, message, action="configure_identity", label="配置会话身份"):
    return {"code": code, "message": message, "action": {"type": action, "label": label}}


def conversation_context(service, *, binding_id=None, session_id=None, scope=None, content=None):
    ctx = g.bot_ctx
    result = {"actor": g.bot_actor, "execution_identity": None, "binding_id": binding_id,
              "agent": None, "memory": {}, "conversation_ready": False, "blocking_reasons": []}
    if ctx is None:
        result["blocking_reasons"] = [_reason("IDENTITY_SETUP_REQUIRED", "请选择租户和执行用户，配置专用Agent")]
        return result
    result["execution_identity"] = {"account_id": ctx.account_id, "user_id": ctx.user_id,
                                    "role": str(getattr(ctx.role, "value", ctx.role))}
    binding, session = None, None
    if session_id:
        session = service.get_object(ctx, "session", {"session_id": session_id})
        binding_id, scope = session.get("binding_id"), session["scope"]
    elif not binding_id:
        binding_id = service.identities.list(ctx)["default_binding_id"]
    if binding_id:
        binding = service.identities.get(ctx, binding_id)
        if binding["state"] != "ready":
            result["blocking_reasons"] = binding["blocking_reasons"] or [_reason("IDENTITY_SETUP_REQUIRED", "请完成专用Agent注册")]
            return result
        agent_id = binding["agent_id"]
        scope = scope if scope is not None else binding["default_scope"]
    elif session:
        agent_id = session["agent_id"]
    else:
        result["blocking_reasons"] = [_reason("IDENTITY_SETUP_REQUIRED", "为当前用户创建 memoryBot 专用身份")]
        return result
    ctx = service._agent_context(ctx, agent_id, session_id or ctx.session_id)
    result["binding_id"] = binding_id
    result["agent"] = {"agent_id": agent_id, "owner_user_id": ctx.user_id,
                       "display_name": binding["display_name"] if binding else agent_id}
    scope = dict(scope or {})
    if binding and scope.get("memory_owners") is None:
        scope["memory_owners"] = binding["default_scope"]["memory_owners"]
    content = content or {}
    files = []
    for file_id in content.get("file_ids", []):
        file = service.get_object(ctx, "file", {"file_id": file_id})
        if file["state"] != "ready":
            result["blocking_reasons"].append(_reason("FILE_NOT_READY", "所选资料正在处理", "retry_context", "重新核对"))
        files.append(file)
    effective = scope
    try:
        scope = service.input_scope(ctx, scope, files)
        effective = scope
        if content.get("template_id"):
            registry = service.templates(ctx)
            template = registry.validate(
                content["template_id"], content.get("text", ""),
                [{"mime_type": parsed_mime_type(file)} for file in files],
                content.get("output_format", "markdown"), ctx=ctx, scope=scope,
                resource_reader=lambda uri: read_template_source(service.gateway, ctx, scope, uri),
            )
            effective = TemplateRegistry.execution_scope(template, ctx, scope)
    except (BotError, PermissionError, NodeNotFoundError, ValueError) as exc:
        result["blocking_reasons"].append(_reason(getattr(exc, "code", "CONTEXT_ADJUSTMENT_REQUIRED"), str(exc)))
    result["scope"] = scope
    result["memory"] = {"authorized_owner_spaces": native_owner_spaces(ctx),
                        "effective_owner_spaces": memory_owners(ctx, effective),
                        "selected_resource_count": len(scope.get("resource_ids", [])),
                        "selected_knowledge_base_count": len(scope.get("knowledge_base_ids", [])),
                        "write_owner_spaces": [ctx.user_space_name(), ctx.agent_space_name()] if binding_id else native_owner_spaces(ctx)}
    result["conversation_ready"] = not result["blocking_reasons"]
    return result


def register_identity_routes(bp, get_service, ok):
    prefix = "/api/v1/bot"

    @bp.get(prefix + "/knowledge-bases")
    def knowledge_bases():
        return ok(get_service().gateway.knowledge_sources().catalog(require_execution_user()))

    @bp.get(prefix + "/identities")
    def identities():
        return ok(get_service().identities.list(require_execution_user()))

    @bp.get(prefix + "/identities/<binding_id>")
    def identity_details(binding_id):
        return ok(get_service().identities.get(require_execution_user(), binding_id))

    @bp.post(prefix + "/identities")
    def create_identity():
        svc, ctx = get_service(), require_execution_user()
        request_id = request.headers.get("Idempotency-Key", "")
        svc.validate_request_id(request_id)
        data = IdentityCreate.model_validate(request.get_json()).model_dump()
        actor = replace(ctx, account_id=g.bot_actor["account_id"], user_id=g.bot_actor["user_id"], role=g.bot_actor["role"])
        status, result = svc.identities.ensure(ctx, data, request_id, actor=actor)
        response, status = ok(result, status)
        if status == 202:
            response.headers["Location"] = prefix + "/identities/" + result["binding_id"]
        return response, status

    @bp.patch(prefix + "/identities/<binding_id>")
    def update_identity(binding_id):
        svc, ctx = get_service(), require_execution_user()
        request_id = request.headers.get("Idempotency-Key", "")
        svc.validate_request_id(request_id)
        data = IdentityUpdate.model_validate(request.get_json()).model_dump(exclude_none=True)
        status, result = svc.identities.update(ctx, binding_id, data, request_id)
        return ok(result, status)

    @bp.get(prefix + "/context")
    def context():
        return ok(conversation_context(get_service(), binding_id=request.args.get("binding_id"),
                                       session_id=request.args.get("session_id")))

    @bp.post(prefix + "/context-preview")
    def preview():
        data = ContextPreview.model_validate(request.get_json())
        if len(data.input.get("file_ids", [])) > 20 or len(data.input.get("text", "").encode()) > 32768:
            raise BotError("INVALID_ARGUMENT", "消息或附件数量超出会话上限")
        result = conversation_context(get_service(), binding_id=data.binding_id, session_id=data.session_id,
                                      scope=data.scope.model_dump(exclude_none=True) if data.scope is not None else None,
                                      content=data.input)
        return ok({"ready": result["conversation_ready"], "issues": result["blocking_reasons"], "context": result})

    @bp.get(prefix + "/memory-sources")
    def memory_sources():
        svc, ctx = get_service(), require_execution_user()
        query, after = request.args.get("q", "").strip().casefold(), request.args.get("after", "")
        limit = int(request.args.get("limit", 30))
        selected = request.args.getlist("selected_owner_space")
        if not 1 <= limit <= 100 or len(query) > 240 or len(selected) > 100:
            raise BotError("INVALID_ARGUMENT", "请核对来源查询条件")
        metadata = svc.memory.get_control_plane_store().read_json(
            svc.memory.get_control_plane_store().agents_path(ctx.account_id), {"agents": {}}
        )["agents"]
        rows = []
        for owner in native_owner_spaces(ctx):
            kind, name = owner.split(":", 1)
            agent = metadata.get(name, {}) if kind == "agent" else {}
            rows.append({"owner_space": owner, "kind": kind, "account_id": ctx.account_id,
                         "display_name": agent.get("display_name") or name,
                         "description": agent.get("description", ""),
                         "owner_user_id": agent.get("owner_user_id", ctx.user_id)})
        rows.sort(key=lambda row: row["owner_space"])
        available = {row["owner_space"]: row for row in rows}
        matches = [row for row in rows if row["owner_space"] > after
                   and query in (row["owner_space"] + row["display_name"] + row["description"]).casefold()]
        page = matches[:limit]
        return ok({"items": page, "next_after": page[-1]["owner_space"] if len(matches) > limit else None,
                   "selected": [available[owner] for owner in selected if owner in available],
                   "unavailable": [{"owner_space": owner, "message": "当前来源需要重新核对授权"}
                                   for owner in selected if owner not in available]})
