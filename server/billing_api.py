"""Authenticated REST API blueprint for Memory Credits billing and ROOT cost-margin views."""

from __future__ import annotations

from collections.abc import Callable

from flask import Blueprint, Response, jsonify, request

from billing.models import credits_to_milli_credits, validate_milli_credits
from billing.rate_edit import RateCardEditConflictError
from billing.service import BillingDisabledError, BillingService


def _json_body(*, allow_empty: bool = False) -> dict:
    if allow_empty and not request.get_data():
        return {}
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    return body


def _parse_bool(value: str | None, *, default: bool = False) -> bool:
    if value is None:
        return default
    lowered = str(value).strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError("invalid boolean query parameter")


def create_billing_blueprint(
    get_service: Callable,
    build_context: Callable,
    error_response: Callable,
) -> Blueprint:
    blueprint = Blueprint("billing_api", __name__)

    def _billing_request(*, require_root: bool = False):
        params = {
            "accountId": request.args.get("account_id") or request.headers.get("X-Account-ID"),
            "userId": request.args.get("user_id") or request.headers.get("X-User-ID"),
        }
        ctx = build_context(params, include_agent_visibility=False)
        if require_root:
            BillingService._require_root(ctx)
        billing = get_service().get_billing_service()
        if billing is None:
            raise BillingDisabledError("billing is disabled")
        return billing, ctx

    def _handle_error(exc: Exception):
        if isinstance(exc, BillingDisabledError):
            return jsonify({"error": str(exc), "code": "BILLING_DISABLED"}), 503
        if isinstance(exc, TimeoutError):
            return jsonify({"error": "billing operation timed out", "code": "BILLING_TIMEOUT", "retryable": True}), 503
        return error_response(exc)

    # ------------------------------------------------------------------
    # Tenant self-service & billing statement APIs (MEMBER / ADMIN / ROOT)
    # ------------------------------------------------------------------

    @blueprint.route("/api/v1/billing/summary", methods=["GET"])
    def billing_summary():
        try:
            billing, ctx = _billing_request()
            result = billing.get_summary(
                ctx,
                account_id=request.args.get("account_id"),
                user_id=request.args.get("user_id"),
                start=request.args.get("from"),
                end=request.args.get("to"),
                group_by=request.args.get("group_by", "meter"),
            )
            return jsonify(result)
        except Exception as exc:
            return _handle_error(exc)

    @blueprint.route("/api/v1/billing/usage", methods=["GET"])
    def billing_usage():
        try:
            billing, ctx = _billing_request()
            limit = int(request.args.get("limit", 100))
            result = billing.get_usage(
                ctx,
                account_id=request.args.get("account_id"),
                user_id=request.args.get("user_id"),
                start=request.args.get("from"),
                end=request.args.get("to"),
                granularity=request.args.get("granularity", "day"),
                limit=limit,
                cursor=request.args.get("cursor"),
                meter_key=request.args.get("meter_key"),
                stage=request.args.get("stage"),
            )
            return jsonify(result)
        except Exception as exc:
            return _handle_error(exc)

    @blueprint.route("/api/v1/billing/storage", methods=["GET"])
    def billing_storage():
        try:
            billing, ctx = _billing_request()
            result = billing.get_storage(
                ctx,
                account_id=request.args.get("account_id"),
                start=request.args.get("from"),
                end=request.args.get("to"),
            )
            return jsonify(result)
        except Exception as exc:
            return _handle_error(exc)

    @blueprint.route("/api/v1/billing/export", methods=["GET"])
    def billing_export():
        try:
            billing, ctx = _billing_request()
            content, content_type, filename = billing.export_statement(
                ctx,
                account_id=request.args.get("account_id"),
                user_id=request.args.get("user_id"),
                start=request.args.get("from"),
                end=request.args.get("to"),
                fmt=request.args.get("format", "json"),
            )
            if content_type.startswith("text/csv"):
                return Response(
                    content,
                    status=200,
                    mimetype="text/csv",
                    headers={
                        "Content-Disposition": f'attachment; filename="{filename}"',
                        "Content-Type": content_type,
                    },
                )
            resp = jsonify(content)
            resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
            return resp
        except Exception as exc:
            return _handle_error(exc)

    @blueprint.route("/api/v1/billing/quota", methods=["GET"])
    def billing_quota():
        try:
            billing, ctx = _billing_request()
            result = billing.get_quota(
                ctx,
                account_id=request.args.get("account_id"),
            )
            return jsonify(result)
        except Exception as exc:
            return _handle_error(exc)

    @blueprint.route("/api/v1/billing/pricing", methods=["GET"])
    def billing_pricing():
        try:
            billing, ctx = _billing_request()
            return jsonify(billing.get_pricing(ctx, account_id=request.args.get("account_id")))
        except Exception as exc:
            return _handle_error(exc)

    @blueprint.route("/api/v1/billing/ledger", methods=["GET"])
    def billing_ledger():
        try:
            billing, ctx = _billing_request()
            limit = int(request.args.get("limit", 50))
            return jsonify(
                billing.get_tenant_ledger(
                    ctx,
                    account_id=request.args.get("account_id"),
                    limit=limit,
                    cursor=request.args.get("cursor"),
                )
            )
        except Exception as exc:
            return _handle_error(exc)

    # ------------------------------------------------------------------
    # Platform operations & cost-margin analysis (STRICTLY ROOT ONLY)
    # ------------------------------------------------------------------

    @blueprint.route("/api/v1/admin/billing/cost-margin", methods=["GET"])
    def admin_cost_margin():
        try:
            billing, ctx = _billing_request(require_root=True)
            result = billing.get_cost_margin(
                ctx,
                account_id=request.args.get("account_id"),
                start=request.args.get("from"),
                end=request.args.get("to"),
                group_by=request.args.get("group_by", "account"),
            )
            return jsonify(result)
        except Exception as exc:
            return _handle_error(exc)

    @blueprint.route("/api/v1/admin/billing/rate-cards", methods=["GET", "POST"])
    def admin_rate_cards():
        try:
            billing, ctx = _billing_request(require_root=True)
            if request.method == "GET":
                result = billing.list_rate_cards(
                    ctx,
                    rate_card_id=request.args.get("rate_card_id"),
                    card_kind=request.args.get("card_kind"),
                    active_only=_parse_bool(request.args.get("active_only"), default=False),
                )
                return jsonify(result)
            body = _json_body()
            if not isinstance(body.get("rules"), list):
                raise ValueError("request body must be an object containing a 'rules' list")
            result = billing.publish_rate_cards(ctx, body["rules"])
            return jsonify(result), 201
        except Exception as exc:
            return _handle_error(exc)

    @blueprint.route("/api/v1/admin/billing/policy", methods=["PUT"])
    def admin_update_policy_rate():
        try:
            billing, ctx = _billing_request(require_root=True)
            return jsonify(billing.update_policy_rate(ctx, _json_body(), account_id=request.args.get("account_id")))
        except RateCardEditConflictError as exc:
            return jsonify({"code": "BILLING_RATE_CONFLICT", "error": str(exc)}), 409
        except Exception as exc:
            return _handle_error(exc)

    @blueprint.route("/api/v1/admin/billing/reconcile", methods=["POST"])
    def admin_reconcile():
        try:
            billing, ctx = _billing_request(require_root=True)
            body = _json_body(allow_empty=True)
            result = billing.reconcile(
                ctx,
                account_id=body.get("account_id"),
                start=body.get("from"),
                end=body.get("to"),
                run_storage_snapshot=body.get("run_storage_snapshot", True),
            )
            return jsonify(result)
        except Exception as exc:
            return _handle_error(exc)

    @blueprint.route("/api/v1/admin/billing/plans", methods=["GET", "POST"])
    def admin_plans():
        try:
            billing, ctx = _billing_request(require_root=True)
            if request.method == "GET":
                return jsonify(billing.list_plans(ctx))
            body = _json_body()
            if "monthly_milli_credits" in body:
                validate_milli_credits(body["monthly_milli_credits"], field="monthly_milli_credits")
            elif "monthly_credits" in body:
                body["monthly_milli_credits"] = credits_to_milli_credits(body["monthly_credits"])
            return jsonify(billing.upsert_plan(ctx, body)), 201
        except Exception as exc:
            return _handle_error(exc)

    @blueprint.route("/api/v1/admin/billing/accounts/<account_id>/subscription", methods=["GET", "PUT"])
    def admin_account_subscription(account_id: str):
        try:
            billing, ctx = _billing_request(require_root=True)
            if request.method == "GET":
                return jsonify(billing.get_subscription(ctx, account_id))
            body = _json_body()
            if "milli_credit_balance" in body:
                validate_milli_credits(body["milli_credit_balance"], field="milli_credit_balance")
            elif "credit_balance" in body:
                body["milli_credit_balance"] = credits_to_milli_credits(body["credit_balance"])
            return jsonify(billing.upsert_subscription(ctx, account_id, body))
        except Exception as exc:
            return _handle_error(exc)

    @blueprint.route("/api/v1/admin/billing/accounts/<account_id>/credits", methods=["POST"])
    def admin_account_credits(account_id: str):
        try:
            billing, ctx = _billing_request(require_root=True)
            body = _json_body()
            if "delta_milli_credits" in body:
                delta = validate_milli_credits(body["delta_milli_credits"], field="delta_milli_credits")
            elif "delta_credits" in body:
                delta = credits_to_milli_credits(body["delta_credits"])
            else:
                raise ValueError("delta_milli_credits or delta_credits is required")
            result = billing.adjust_credits(
                ctx,
                account_id,
                entry_type=str(body.get("entry_type") or "topup"),
                delta_milli_credits=delta,
                idempotency_key=body.get("idempotency_key"),
                ref_type=str(body.get("ref_type") or ""),
                ref_id=str(body.get("ref_id") or ""),
                note=str(body.get("note") or ""),
            )
            return jsonify(result), 201
        except Exception as exc:
            return _handle_error(exc)

    @blueprint.route("/api/v1/admin/billing/accounts/<account_id>/ledger", methods=["GET"])
    def admin_account_ledger(account_id: str):
        try:
            billing, ctx = _billing_request(require_root=True)
            limit = int(request.args.get("limit", 100))
            return jsonify(
                billing.list_ledger_entries(
                    ctx,
                    account_id,
                    limit=limit,
                    cursor=request.args.get("cursor"),
                )
            )
        except Exception as exc:
            return _handle_error(exc)

    return blueprint
