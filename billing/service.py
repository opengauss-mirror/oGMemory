"""High-level BillingService enforcing 3-role visibility boundaries, exports, and ROOT ops."""

from __future__ import annotations

import csv
import io
import logging
from collections import defaultdict
from datetime import datetime
from time import monotonic
from typing import Any
from uuid import uuid4

from billing.calculator import CreditCalculator
from billing.collector import MeteringCollector
from billing.context import BillingContext
from billing.models import (
    AccountSubscription,
    BillingConfig,
    BillingPlan,
    CreditLedgerEntry,
    CreditUsageEvent,
    QuotaDecision,
    RateCardPublicationExpiredError,
    RateCardRule,
    StorageSnapshot,
    ensure_utc,
    iso_utc,
    milli_credits_to_credits,
    utc_now,
    validate_quota_policy,
)
from billing.quota import QuotaGuard
from billing.rate_edit import (
    RateCardEdit,
    RateCardEditConflictError,
    editable_meter,
    exact_credits,
    selector,
)
from billing.storage_meter import StorageMeteringJob
from billing.store import BillingStore, sanitize_customer_payload
from billing.webhook import BillingWebhookDispatcher

logger = logging.getLogger("ogmem.billing.service")

_CSV_COLUMNS: tuple[str, ...] = (
    "occurred_at",
    "event_id",
    "account_id",
    "user_id",
    "agent_id",
    "session_id",
    "transport",
    "stage",
    "meter_key",
    "billing_mode",
    "input_units",
    "unit_name",
    "credits",
    "milli_credits",
    "rate_card_version",
    "resource_type",
    "owner_space",
    "refresh_pending",
)

_VALID_LEDGER_ENTRY_TYPES = frozenset({"grant", "topup", "deduct", "refund", "expire", "adjust"})


def _normalize_role(ctx: Any) -> str:
    role = getattr(ctx, "role", "MEMBER")
    value = role.value if hasattr(role, "value") else str(role or "MEMBER")
    return value.strip().upper()


def _parse_optional_dt(value: datetime | str | None) -> datetime | None:
    if value is None or value == "":
        return None
    return ensure_utc(value)


def _safe_csv_cell(value: Any) -> Any:
    if isinstance(value, str) and (
        value.startswith(("\t", "\r", "\n"))
        or value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
    ):
        return "'" + value
    return value


class BillingDisabledError(RuntimeError):
    """Raised when billing endpoints are accessed while billing.enabled is False."""


class BillingService:
    """Facade coordinating metering, quota checks, exports, and ROOT billing administration."""

    def __init__(
        self,
        *,
        config: BillingConfig,
        store: BillingStore,
        calculator: CreditCalculator | None = None,
        collector: MeteringCollector | None = None,
        storage_meter: StorageMeteringJob | None = None,
        quota_guard: QuotaGuard | None = None,
        webhook: BillingWebhookDispatcher | None = None,
        audit_service: Any | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._calculator = calculator or CreditCalculator(
            rate_card_path=config.rate_card_path,
            store=store,
        )
        self._webhook = webhook or BillingWebhookDispatcher(
            default_url=config.webhook_url,
            default_secret=config.webhook_secret,
            start_worker=False,
        )
        self._quota_guard = quota_guard or QuotaGuard(
            store=store,
            mode=config.quota_enforcement_mode,
            cache_ttl_sec=config.quota_cache_ttl_sec,
            webhook=self._webhook,
            quota_exempt_meters=self._calculator.policy.quota_exempt_meters,
            quota_override=self._capability_quota_override,
        )
        self._collector = collector or MeteringCollector(
            store=store,
            calculator=self._calculator,
            flush_interval_ms=config.flush_interval_ms,
            flush_batch_size=config.flush_batch_size,
            queue_max_size=config.queue_max_size,
            wal_fallback_dir=config.wal_fallback_dir,
            start_worker=True,
        )
        self._storage_meter = storage_meter
        self._audit = audit_service
        for plan in self._calculator.policy.plans:
            try:
                self._store.upsert_plan(plan, only_if_absent=True)
            except Exception:
                logger.warning("Failed to seed billing plan %s", plan.plan_id, exc_info=True)

    @property
    def config(self) -> BillingConfig:
        return self._config

    @property
    def store(self) -> BillingStore:
        return self._store

    @property
    def calculator(self) -> CreditCalculator:
        return self._calculator

    @property
    def collector(self) -> MeteringCollector:
        return self._collector

    @property
    def quota_guard(self) -> QuotaGuard:
        return self._quota_guard

    @property
    def storage_meter(self) -> StorageMeteringJob | None:
        return self._storage_meter

    @property
    def webhook(self) -> BillingWebhookDispatcher:
        return self._webhook

    def set_audit_service(self, audit_service: Any) -> None:
        self._audit = audit_service

    def build_provider_sink(self):
        return self._collector.build_provider_sink()

    # ------------------------------------------------------------------
    # Hot-path recording & quota checks
    # ------------------------------------------------------------------

    def _capability_quota_override(self, account_id: str, meter_key: str) -> bool | None:
        calc = self._calculator
        calc.sync_from_store(strict=True, if_changed=True)
        if not calc.has_quota_override(meter_key):
            return None
        mode, card = self._store.get_account_pricing_at(account_id, utc_now()) or ("managed", "default")
        rule = calc.active_capability_rule(card, mode, meter_key)
        return rule.quota_exempt if rule else None

    def check_quota(self, ctx: Any, meter_key: str) -> QuotaDecision:
        account_id = str(getattr(ctx, "account_id", "") or "").strip()
        if not account_id:
            return QuotaDecision(action="allow", mode=self._config.quota_enforcement_mode)
        return self._quota_guard.check(account_id, meter_key)

    def evaluate_quota_for_account(self, account_id: str, meter_key: str = "") -> QuotaDecision:
        return self._quota_guard.evaluate(account_id, meter_key)

    def record_operation(
        self,
        *,
        meter_key: str | None = None,
        stage: str,
        ctx: BillingContext | Any | None = None,
        input_units: int = 0,
        unit_name: str = "call",
        sub_operation: str = "*",
        metrics: dict[str, int | float] | None = None,
        effective_duration_ms: int | None = None,
        retry_count: int = 0,
        retry_excluded_ms: int = 0,
        idempotency_key: str | None = None,
        account_id: str | None = None,
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        trace_id: str | None = None,
        transport: str | None = None,
        billing_mode: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> CreditUsageEvent | None:
        return self._collector.record_credit_operation(
            meter_key=meter_key,
            stage=stage,
            input_units=input_units,
            unit_name=unit_name,
            sub_operation=sub_operation,
            metrics=metrics,
            effective_duration_ms=effective_duration_ms,
            retry_count=retry_count,
            retry_excluded_ms=retry_excluded_ms,
            idempotency_key=idempotency_key,
            ctx=ctx,
            account_id=account_id,
            user_id=user_id,
            agent_id=agent_id,
            session_id=session_id,
            trace_id=trace_id,
            transport=transport,
            billing_mode=billing_mode,
            resolve_subscription=True,
            metadata=metadata,
        )

    def flush(self, timeout: float = 5.0) -> dict[str, int]:
        return self._collector.flush(timeout=timeout)

    def shutdown(self, timeout: float = 5.0) -> bool:
        deadline = monotonic() + max(0.0, timeout)

        def remaining() -> float:
            return max(0.0, deadline - monotonic())

        storage_done = self._storage_meter is None or self._storage_meter.stop(timeout=remaining())
        webhook_done = True
        try:
            collector_done = self._collector.close(timeout=remaining())
        finally:
            try:
                self._webhook.close(timeout=remaining())
            except TimeoutError:
                webhook_done = False
        return storage_done and collector_done and webhook_done

    # ------------------------------------------------------------------
    # Role enforcement helpers (3-role visibility hard boundary)
    # ------------------------------------------------------------------

    @staticmethod
    def _require_root(ctx: Any) -> None:
        if _normalize_role(ctx) != "ROOT":
            raise PermissionError("ROOT role is required for platform billing operations")

    @staticmethod
    def _resolve_tenant_scope(
        ctx: Any,
        *,
        requested_account_id: str | None = None,
        requested_user_id: str | None = None,
        allow_member: bool = True,
    ) -> tuple[str, str | None]:
        role = _normalize_role(ctx)
        actor_account = str(getattr(ctx, "account_id", "") or "").strip()
        actor_user = str(getattr(ctx, "user_id", "") or "").strip()

        if role == "ROOT":
            account_id = str(requested_account_id or actor_account).strip()
            if not account_id:
                raise ValueError("account_id is required")
            user_id = str(requested_user_id).strip() if requested_user_id else None
            return account_id, user_id

        if not actor_account:
            raise PermissionError("Billing requires an authenticated tenant")
        if role == "ADMIN":
            if requested_account_id and requested_account_id.strip() != actor_account:
                raise PermissionError("ADMIN cannot query billing data for another account")
            user_id = str(requested_user_id).strip() if requested_user_id else None
            return actor_account, user_id

        # MEMBER
        if not actor_user:
            raise PermissionError("Billing requires an authenticated member")
        if not allow_member:
            raise PermissionError("Tenant storage billing view requires ADMIN or ROOT role")
        if requested_account_id and requested_account_id.strip() != actor_account:
            raise PermissionError("MEMBER cannot query billing data for another account")
        if requested_user_id and requested_user_id.strip() != actor_user:
            raise PermissionError("MEMBER can only view their own billing usage")
        return actor_account, actor_user

    def _record_audit(
        self,
        ctx: Any,
        *,
        account_id: str,
        target: str,
        action: str,
        result: str = "success",
        details: dict[str, Any] | None = None,
    ) -> None:
        if self._audit is None:
            return
        try:
            actor = str(getattr(ctx, "user_id", "") or _normalize_role(ctx))
            trace_id = str(getattr(ctx, "trace_id", "") or uuid4())
            self._audit.record(
                account_id or str(getattr(ctx, "account_id", "") or "system"),
                actor=actor,
                target=target,
                action=action,
                result=result,
                trace_id=trace_id,
                details=details or {},
            )
        except Exception as exc:
            logger.warning("Failed to write billing audit log action=%s: %s", action, exc)

    # ------------------------------------------------------------------
    # Tenant self-service queries & exports (strictly sanitized)
    # ------------------------------------------------------------------

    def _read_freshness(self) -> dict[str, bool]:
        try:
            pending = self._collector.flush_pending(timeout=0.25)
        except TimeoutError:
            pending = True
        return {"refresh_pending": True} if pending else {}

    def get_summary(
        self,
        ctx: Any,
        *,
        account_id: str | None = None,
        user_id: str | None = None,
        start: datetime | str | None = None,
        end: datetime | str | None = None,
        group_by: str = "meter",
    ) -> dict[str, Any]:
        target_account, target_user = self._resolve_tenant_scope(
            ctx,
            requested_account_id=account_id,
            requested_user_id=user_id,
            allow_member=True,
        )
        freshness = self._read_freshness()
        raw = self._store.query_summary(
            target_account,
            user_id=target_user,
            start=_parse_optional_dt(start),
            end=_parse_optional_dt(end),
            group_by=group_by,
        )
        return sanitize_customer_payload({**raw, **freshness})

    def get_usage(
        self,
        ctx: Any,
        *,
        account_id: str | None = None,
        user_id: str | None = None,
        start: datetime | str | None = None,
        end: datetime | str | None = None,
        granularity: str = "day",
        limit: int = 100,
        cursor: str | None = None,
        meter_key: str | None = None,
        stage: str | None = None,
    ) -> dict[str, Any]:
        target_account, target_user = self._resolve_tenant_scope(
            ctx,
            requested_account_id=account_id,
            requested_user_id=user_id,
            allow_member=True,
        )
        freshness = self._read_freshness()
        raw = self._store.query_usage(
            target_account,
            user_id=target_user,
            start=_parse_optional_dt(start),
            end=_parse_optional_dt(end),
            granularity=granularity,
            limit=limit,
            cursor=cursor,
            meter_key=meter_key,
            stage=stage,
        )
        return sanitize_customer_payload({**raw, **freshness})

    def get_storage(
        self,
        ctx: Any,
        *,
        account_id: str | None = None,
        start: datetime | str | None = None,
        end: datetime | str | None = None,
    ) -> dict[str, Any]:
        target_account, _ = self._resolve_tenant_scope(
            ctx,
            requested_account_id=account_id,
            allow_member=False,
        )
        raw = self._store.query_storage(
            target_account,
            start=_parse_optional_dt(start),
            end=_parse_optional_dt(end),
        )
        return sanitize_customer_payload(raw)

    def get_quota(
        self,
        ctx: Any,
        *,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        target_account, _ = self._resolve_tenant_scope(
            ctx,
            requested_account_id=account_id,
            allow_member=True,
        )
        freshness = self._read_freshness()
        decision = self._quota_guard.evaluate(target_account, use_cache=False)
        if _normalize_role(ctx) not in {"ADMIN", "ROOT"}:
            return sanitize_customer_payload({**decision.to_status_dict(), **freshness})
        payload = decision.to_dict()
        sub = self._store.get_subscription(target_account)
        if sub is not None:
            payload["plan_id"] = sub.plan_id
            payload["status"] = sub.status
            plan = self._store.get_plan(sub.plan_id)
            if plan is not None:
                payload["plan_name"] = plan.name
            payload["overage_action"] = decision.overage_action
            payload["billing_mode"] = sub.billing_mode
            payload["alert_threshold_pct"] = decision.alert_threshold_pct
        return sanitize_customer_payload({**payload, **freshness})

    def get_pricing(self, ctx: Any, *, account_id: str | None = None) -> dict[str, Any]:
        account, _ = self._resolve_tenant_scope(ctx, requested_account_id=account_id)
        self._calculator.sync_from_store(strict=True, if_changed=True)
        pricing_at = utc_now()
        mode, card_id = self._store.get_account_pricing_at(account, pricing_at) or ("managed", "default")
        rules = [
            self._calculator.policy.public_rule(
                rule, self._calculator.operation_display_credits(rule, mode), pricing_at=pricing_at,
            )
            for rule in self._calculator.effective_credit_rules(card_id, mode, pricing_at=pricing_at)
        ]
        capability_rules = {
            meter: self._calculator.active_capability_rule(card_id, mode, meter)
            for meter in {row["meter_key"] for row in rules}
        }
        if _normalize_role(ctx) == "ROOT":
            stored = {(selector(rule), rule.version): rule for rule in self._store.list_rate_cards(
                card_kind="credit_rule", active_only=True,
            )}
            for row in rules:
                key = (row["rate_card_id"], row["meter_key"], row["billing_mode"], row["sub_operation"])
                if (rule := stored.get((key, row["version"]))) is not None and editable_meter(rule.meter_key):
                    row.update(
                        editable=True, editable_governance=rule == capability_rules[rule.meter_key],
                        base_credits_decimal=exact_credits(rule.base_milli_credits),
                        step_credits_decimal=exact_credits(rule.step_milli_credits), unit_step_decimal=str(rule.unit_step),
                        editable_metrics=self._calculator.policy.versioned_metrics(rule.meter_key, rule.match_model),
                    )
        catalog = self._calculator.policy.to_public_catalog(
            active_rules=rules, capability_rules=capability_rules, plans=[],
        )
        catalog["billing_mode"] = mode
        catalog["rate_card_version"] = max((rule["version"] for rule in rules), default=catalog["rate_card_version"])
        return sanitize_customer_payload(catalog)

    def get_tenant_ledger(
        self, ctx: Any, *, account_id: str | None = None, limit: int = 50, cursor: str | None = None
    ) -> dict[str, Any]:
        account, _ = self._resolve_tenant_scope(ctx, requested_account_id=account_id, allow_member=False)
        return sanitize_customer_payload({
            "account_id": account,
            "quota": self.get_quota(ctx, account_id=account),
            "ledger": self._store.list_ledger_entries(account, limit=limit, cursor=cursor),
        })

    def export_statement(
        self,
        ctx: Any,
        *,
        account_id: str | None = None,
        user_id: str | None = None,
        start: datetime | str | None = None,
        end: datetime | str | None = None,
        fmt: str = "json",
    ) -> tuple[str | dict[str, Any], str, str]:
        """Export a billing statement as content, MIME type, and filename."""
        normalized_fmt = str(fmt or "json").strip().lower()
        if normalized_fmt not in {"json", "csv"}:
            raise ValueError("format must be csv or json")

        target_account, target_user = self._resolve_tenant_scope(
            ctx,
            requested_account_id=account_id,
            requested_user_id=user_id,
            allow_member=True,
        )
        freshness = self._read_freshness()
        start_dt = _parse_optional_dt(start)
        end_dt = _parse_optional_dt(end) or utc_now()

        all_events: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            page = self._store.query_usage(
                target_account,
                user_id=target_user,
                start=start_dt,
                end=end_dt,
                granularity="raw",
                limit=500,
                cursor=cursor,
            )
            all_events.extend(sanitize_customer_payload(page.get("events") or []))
            if not page.get("truncated") or not page.get("next_cursor"):
                break
            cursor = str(page["next_cursor"])

        if not target_user:
            storage = self._store.query_storage(target_account, start=start_dt, end=end_dt)
            for entry in storage["snapshots"]:
                snapshot = StorageSnapshot.from_dict(entry)
                row = snapshot.to_dict()
                vectors = snapshot.resource_type == "vector_index"
                row.update(
                    occurred_at=row["snapshot_hour"],
                    event_id=f"storage:{row['snapshot_hour']}:{snapshot.owner_space}:{snapshot.resource_type}",
                    stage="storage_snapshot",
                    input_units=snapshot.object_count if vectors else snapshot.logical_bytes,
                    unit_name="vectors" if vectors else "bytes",
                )
                all_events.append(row)
            all_events.sort(key=lambda row: (ensure_utc(row["occurred_at"]), row["event_id"]), reverse=True)

        safe_account = "".join(c if c.isalnum() or c in "-_" else "_" for c in target_account)
        filename = f"ogmemory-billing-{safe_account}" + ("-refresh-pending" if freshness else "")
        if normalized_fmt == "json":
            totals = defaultdict(lambda: {"events": 0, "input_units": 0, "milli_credits": 0})
            for row in all_events:
                meter = totals[row["meter_key"]]
                meter["events"] += 1
                meter["input_units"] += row["input_units"]
                meter["milli_credits"] += row["milli_credits"]
            breakdown = [
                {"meter_key": key, **values, "credits": milli_credits_to_credits(values["milli_credits"])}
                for key, values in sorted(totals.items(), key=lambda item: (-item[1]["milli_credits"], item[0]))
            ]
            total = sum(meter["milli_credits"] for meter in breakdown)
            summary = {
                "account_id": target_account, "group_by": "meter", "breakdown": breakdown,
                "period": {"from": iso_utc(start_dt) if start_dt else None, "to": iso_utc(end_dt)},
                "event_count": len(all_events), "total_milli_credits": total,
                "total_credits": milli_credits_to_credits(total),
            }
            if target_user:
                summary["user_id"] = target_user
            payload = {"summary": summary, "events": all_events, "event_count": len(all_events), **freshness}
            return sanitize_customer_payload(payload), "application/json", f"{filename}.json"

        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(_CSV_COLUMNS), extrasaction="ignore")
        writer.writeheader()
        for ev in all_events:
            row = {**ev, **freshness}
            row.setdefault("credits", milli_credits_to_credits(int(row.get("milli_credits", 0))))
            writer.writerow({key: _safe_csv_cell(value) for key, value in row.items()})
        return buf.getvalue(), "text/csv; charset=utf-8", f"{filename}.csv"

    # ------------------------------------------------------------------
    # Platform operations & dark-ledger cost margin (STRICTLY ROOT ONLY)
    # ------------------------------------------------------------------

    def get_cost_margin(
        self,
        ctx: Any,
        *,
        account_id: str | None = None,
        start: datetime | str | None = None,
        end: datetime | str | None = None,
        group_by: str = "account",
    ) -> dict[str, Any]:
        self._require_root(ctx)
        self._collector.flush()
        return self._store.query_cost_margin(
            account_id=account_id or None,
            start=_parse_optional_dt(start),
            end=_parse_optional_dt(end),
            group_by=group_by,
            credit_price_micros=self._calculator.credit_price_micros,
        )

    def list_rate_cards(
        self,
        ctx: Any,
        *,
        rate_card_id: str | None = None,
        card_kind: str | None = None,
        active_only: bool = False,
    ) -> dict[str, Any]:
        self._require_root(ctx)
        rules = self._store.list_rate_cards(
            rate_card_id=rate_card_id,
            card_kind=card_kind,
            active_only=active_only,
        )
        if not rules:
            rules = self._calculator.default_rules
            if rate_card_id:
                rules = [r for r in rules if r.rate_card_id == rate_card_id]
            if card_kind:
                rules = [r for r in rules if r.card_kind == card_kind]
            if active_only:
                now = utc_now()
                rules = [
                    r for r in rules
                    if ensure_utc(r.effective_from) <= now
                    and (r.effective_to is None or now < ensure_utc(r.effective_to))
                ]
        return {
            "count": len(rules),
            "rules": [r.to_dict() for r in rules],
        }

    def publish_rate_cards(self, ctx: Any, raw_rules: list[dict[str, Any]]) -> dict[str, Any]:
        self._require_root(ctx)
        if not isinstance(raw_rules, list) or not raw_rules:
            raise ValueError("rules must be a non-empty list")
        parsed = [RateCardRule.from_dict(item) for item in raw_rules]
        for rule in parsed:
            if rule.metric is not None and rule.metric not in self._calculator.policy.versioned_metrics(
                rule.meter_key, rule.match_model,
            ):
                raise ValueError("this operation does not supply the selected billing metric")
        target = f"rate_card:{parsed[0].rate_card_id}"
        account_id = str(getattr(ctx, "account_id", "") or "system")
        try:
            new_version = self._store.publish_rate_cards(parsed, preserve_version=False)
        except RateCardPublicationExpiredError as exc:
            self._record_audit(
                ctx, account_id=account_id, target=target, action="billing.rate_card.publish_expired",
                result="expired", details={"version": exc.version, "rule_count": len(parsed),
                                           "expired_rule_count": exc.expired_rule_count},
            )
            raise
        self._calculator.sync_from_store()
        self._record_audit(
            ctx,
            account_id=account_id,
            target=target,
            action="billing.rate_card.published",
            details={"version": new_version, "rule_count": len(parsed)},
        )
        return {
            "ok": True,
            "version": new_version,
            "rule_count": len(parsed),
        }

    def update_policy_rate(self, ctx: Any, payload: dict[str, Any], *, account_id: str | None = None) -> dict[str, Any]:
        self._require_root(ctx)
        account, _ = self._resolve_tenant_scope(ctx, requested_account_id=account_id)
        edit = RateCardEdit.from_payload(payload)
        catalog = self.get_pricing(ctx, account_id=account)
        selected = next((
            row for row in catalog["rules"]
            if row.get("editable") and row["version"] == edit.expected_version and (
                row["rate_card_id"], row["meter_key"], row["billing_mode"], row["sub_operation"],
            ) == edit.key
        ), None)
        if selected is None:
            raise RateCardEditConflictError("refresh pricing and select an active account rate")
        if (edit.label is not None or edit.quota_exempt is not None) and not selected["editable_governance"]:
            raise ValueError("select the governing capability rate for this account")
        if edit.metric is not None and edit.metric not in selected["editable_metrics"]:
            raise ValueError("this operation does not supply the selected billing metric")
        card, meter, mode, operation = edit.key
        details = {
            "rate_card_id": card, "meter_key": meter, "billing_mode": mode, "sub_operation": operation,
            "previous_version": edit.expected_version, "base_milli_credits": edit.base_milli_credits,
            "unit_step": edit.unit_step, "step_milli_credits": edit.step_milli_credits, "metric": edit.metric,
            "label": edit.label, "quota_exempt": edit.quota_exempt,
        }
        audit = {
            "log_id": str(uuid4()), "actor": str(getattr(ctx, "user_id", "") or _normalize_role(ctx)),
            "target": f"rate_card:{card}", "action": "billing.policy.updated", "timestamp": iso_utc(),
            "result": "success", "trace_id": str(getattr(ctx, "trace_id", "") or uuid4()), "details": details,
        }
        version = self._store.publish_rate_cards([], edit=edit, audit=(account, audit))
        return {**self.get_pricing(ctx, account_id=account), "updated_rule_version": version}

    def reconcile(
        self,
        ctx: Any,
        *,
        account_id: str | None = None,
        start: datetime | str | None = None,
        end: datetime | str | None = None,
        run_storage_snapshot: bool = True,
    ) -> dict[str, Any]:
        self._require_root(ctx)
        if account_id is not None and (not isinstance(account_id, str) or not account_id.strip()):
            raise ValueError("account_id must be a non-empty string")
        scoped_account = account_id.strip() if account_id else None
        if not isinstance(run_storage_snapshot, bool):
            raise ValueError("run_storage_snapshot must be a boolean")
        start_dt, end_dt = _parse_optional_dt(start), _parse_optional_dt(end)
        if start_dt is not None and end_dt is not None and start_dt > end_dt:
            raise ValueError("from must be no later than to")
        flushed = self._collector.flush()
        snapshots_written = 0
        if run_storage_snapshot and self._storage_meter is not None:
            snaps = self._storage_meter.run_once(account_id=scoped_account)
            snapshots_written = len(snaps)
        reconciled = self._store.reconcile_rollups(
            account_id=scoped_account,
            start=start_dt,
            end=end_dt,
        )
        self._quota_guard.invalidate(scoped_account)
        self._record_audit(
            ctx,
            account_id=scoped_account or str(getattr(ctx, "account_id", "") or "system"),
            target=f"billing:reconcile:{scoped_account or '*'}",
            action="billing.reconcile",
            details={
                "flushed": flushed,
                "snapshots_written": snapshots_written,
                "reconciled": reconciled,
            },
        )
        return {
            "ok": True,
            "flushed": flushed,
            "storage_snapshots_written": snapshots_written,
            **reconciled,
        }

    # ------------------------------------------------------------------
    # Phase 2 ready admin APIs (plans, subscriptions, credits wallet)
    # ------------------------------------------------------------------

    def list_plans(self, ctx: Any) -> dict[str, Any]:
        self._require_root(ctx)
        plans = self._store.list_plans()
        return {"count": len(plans), "plans": [p.to_dict() for p in plans]}

    def upsert_plan(self, ctx: Any, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_root(ctx)
        if (policy := payload.get("quota_policy")) is not None:
            validate_quota_policy(policy)
        validate_quota_policy({"monthly_milli_credits": payload.get("monthly_milli_credits")})
        plan = BillingPlan.from_dict(payload)
        saved = self._store.upsert_plan(plan)
        self._quota_guard.invalidate()
        self._record_audit(
            ctx,
            account_id=str(getattr(ctx, "account_id", "") or "system"),
            target=f"plan:{saved.plan_id}",
            action="billing.plan.upserted",
            details={"plan_id": saved.plan_id, "monthly_milli_credits": saved.monthly_milli_credits},
        )
        return saved.to_dict()

    def get_subscription(self, ctx: Any, account_id: str) -> dict[str, Any]:
        self._require_root(ctx)
        sub = self._store.get_subscription(account_id)
        if sub is None:
            raise FileNotFoundError(f"subscription not found for account: {account_id}")
        return sub.to_dict()

    def upsert_subscription(
        self, ctx: Any, account_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_root(ctx)
        if (policy := payload.get("quota_overrides")) is not None:
            validate_quota_policy(policy)
        validate_quota_policy({"alert_threshold_pct": payload.get("alert_threshold_pct")})
        merged = {**payload, "account_id": account_id}
        sub = AccountSubscription.from_dict(merged)
        saved = self._store.upsert_subscription(sub)
        self._quota_guard.invalidate(account_id)
        self._record_audit(
            ctx,
            account_id=account_id,
            target=f"subscription:{account_id}",
            action="billing.subscription.upserted",
            details={"plan_id": saved.plan_id, "status": saved.status},
        )
        return saved.to_dict()

    def adjust_credits(
        self,
        ctx: Any,
        account_id: str,
        *,
        entry_type: str,
        delta_milli_credits: int,
        idempotency_key: str | None = None,
        ref_type: str = "",
        ref_id: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        self._require_root(ctx)
        etype = str(entry_type or "").strip().lower()
        if etype not in _VALID_LEDGER_ENTRY_TYPES:
            raise ValueError(f"entry_type must be one of {sorted(_VALID_LEDGER_ENTRY_TYPES)}")
        idem = str(idempotency_key or "").strip() or f"ledger:{account_id}:{etype}:{uuid4().hex}"
        entry = CreditLedgerEntry(
            account_id=account_id,
            idempotency_key=idem,
            entry_type=etype,
            delta_milli_credits=delta_milli_credits,
            ref_type=ref_type,
            ref_id=ref_id,
            note=note,
        )
        recorded, sub = self._store.append_ledger_entry(entry)
        self._quota_guard.invalidate(account_id)
        if recorded.ledger_id == entry.ledger_id:
            self._record_audit(
                ctx,
                account_id=account_id,
                target=f"credits:{account_id}",
                action=f"billing.credits.{recorded.entry_type}",
                details={
                    "ledger_id": recorded.ledger_id,
                    "delta_milli_credits": recorded.delta_milli_credits,
                    "balance_after": recorded.balance_after,
                },
            )
        return {
            "ok": True,
            "entry": recorded.to_dict(),
            "subscription": sub.to_dict(),
        }

    def list_ledger_entries(
        self,
        ctx: Any,
        account_id: str,
        *,
        limit: int = 100,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        self._require_root(ctx)
        return self._store.list_ledger_entries(account_id, limit=limit, cursor=cursor)
