"""Progressive QuotaGuard supporting shadow observation and enforce modes.

Phase 1 defaults to ``mode="shadow"`` (zero blocking, telemetry & quota readout).
Phase 2 switches to ``mode="enforce"`` with:
- < alert_threshold_pct (default 80%): allow
- alert_threshold_pct .. < 100%: allow + deduplicated warning webhook + warning flag
- >= 100% (or depleted wallet): degrade (disable high-cost background tasks) or
  reject (HTTP 402/429, MCP QUOTA_EXCEEDED).
- ``op.memory.delete``, health checks, and billing read APIs are ALWAYS exempt.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from billing.context import record_quota_warning
from billing.models import (
    AccountSubscription,
    BillingPlan,
    MeterKey,
    QuotaDecision,
    QuotaExceededError,
    utc_now,
    validate_quota_policy,
)
from billing.store import BillingStore, current_month_window
from billing.webhook import (
    EVENT_QUOTA_DEGRADED,
    EVENT_QUOTA_EXCEEDED,
    EVENT_QUOTA_WARNING,
    BillingWebhookDispatcher,
)

logger = logging.getLogger("ogmem.billing.quota")

DEFAULT_DEGRADED_DISABLE: tuple[str, ...] = (
    "skill_sedimentation",
    "directory_summary",
    "query_planner_llm",
    "rolling_compress_llm",
)


class QuotaGuard:
    """TTL-cached progressive quota check gate."""

    def __init__(
        self,
        *,
        store: BillingStore,
        mode: str = "shadow",
        cache_ttl_sec: int = 15,
        webhook: BillingWebhookDispatcher | None = None,
        quota_exempt_meters: frozenset[str] | None = None,
        quota_override: Callable[[str, str], bool | None] | None = None,
    ) -> None:
        normalized = str(mode or "shadow").strip().lower()
        if normalized not in {"shadow", "enforce"}:
            raise ValueError("quota mode must be shadow or enforce")
        self._store = store
        self._mode = normalized
        self._cache_ttl_sec = max(0, int(cache_ttl_sec))
        self._webhook = webhook
        self._quota_exempt_meters = MeterKey.QUOTA_EXEMPT_METERS if quota_exempt_meters is None else quota_exempt_meters
        self._quota_override = quota_override
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, QuotaDecision]] = {}
        self._sent_alerts: set[tuple[str, str, str]] = set()

    @property
    def mode(self) -> str:
        return self._mode

    def invalidate(self, account_id: str | None = None) -> None:
        with self._lock:
            if account_id is None:
                self._cache.clear()
            else:
                self._cache.pop(account_id, None)

    def _emit_alert_once(
        self,
        account_id: str,
        event_type: str,
        decision: QuotaDecision,
        webhook_url: str,
    ) -> None:
        if self._webhook is None:
            return
        month_bucket = utc_now().strftime("%Y-%m")
        dedup_key = (account_id, event_type, month_bucket)
        with self._lock:
            if dedup_key in self._sent_alerts:
                return
            self._sent_alerts.add(dedup_key)
        accepted = False
        try:
            accepted = self._webhook.emit(
                event_type,
                decision.to_dict(),
                url=webhook_url or None,
                idempotency_key=f"{event_type}:{account_id}:{month_bucket}",
            )
        except Exception:
            logger.warning("Could not queue billing quota alert %s", event_type, exc_info=True)
        finally:
            if not accepted:
                with self._lock:
                    self._sent_alerts.discard(dedup_key)

    def _wallet_has_activity(self, account_id: str) -> bool:
        cursor = None
        while True:
            page = self._store.list_ledger_entries(account_id, limit=100, cursor=cursor)
            if any(entry["delta_milli_credits"] for entry in page["entries"]):
                return True
            cursor = page["next_cursor"]
            if cursor is None:
                return False

    def evaluate(
        self,
        account_id: str,
        meter_key: str = "",
        *,
        use_cache: bool = True,
    ) -> QuotaDecision:
        """Evaluate current quota state for ``account_id`` without raising."""
        exempt = meter_key in self._quota_exempt_meters or meter_key in MeterKey.QUOTA_EXEMPT_METERS
        if self._quota_override is not None and meter_key and meter_key not in MeterKey.QUOTA_EXEMPT_METERS:
            try:
                override = self._quota_override(account_id, meter_key)
                if override is not None:
                    exempt = override
            except Exception as exc:
                if self._mode != "shadow":
                    raise
                logger.warning("Shadow quota policy lookup failed for account %r: %s", account_id, exc)
        if exempt:
            return QuotaDecision(
                action="allow",
                mode=self._mode,
                account_id=account_id,
                meter_key=meter_key,
                reason="quota_exempt",
            )

        now_mono = time.monotonic()
        if use_cache and self._cache_ttl_sec > 0:
            with self._lock:
                cached = self._cache.get(account_id)
                if cached is not None and cached[0] > now_mono:
                    base = cached[1]
                    return QuotaDecision(
                        action=base.action,
                        mode=self._mode,
                        account_id=base.account_id,
                        meter_key=meter_key or base.meter_key,
                        used_milli_credits=base.used_milli_credits,
                        limit_milli_credits=base.limit_milli_credits,
                        balance_milli_credits=base.balance_milli_credits,
                        usage_pct=base.usage_pct,
                        warning=base.warning,
                        degraded_flags=dict(base.degraded_flags),
                        reason=base.reason,
                        http_status=base.http_status,
                        alert_threshold_pct=base.alert_threshold_pct,
                        overage_action=base.overage_action,
                    )

        start_dt, end_dt = current_month_window()
        try:
            used_milli = self._store.get_period_credit_usage(account_id, start=start_dt, end=end_dt)
            sub: AccountSubscription | None = self._store.get_subscription(account_id)
            plan: BillingPlan | None = self._store.get_plan(sub.plan_id) if sub is not None else None
            policy: dict[str, Any] = {
                "monthly_milli_credits": plan.monthly_milli_credits if plan is not None else 0,
                "alert_threshold_pct": sub.alert_threshold_pct if sub is not None else 80,
            }
            for overrides in (plan.quota_policy if plan else {}, sub.quota_overrides if sub else {}):
                policy.update((key, value) for key, value in overrides.items() if value is not None)
            validate_quota_policy(policy)

            limit_milli = int(policy["monthly_milli_credits"])
            alert_pct = int(policy["alert_threshold_pct"])
            overage_action = policy.get("overage_action", "degrade").strip().lower()
            reject_status = int(policy.get("reject_http_status", 402))
            degraded_disable = tuple(policy.get("degraded_disable", DEFAULT_DEGRADED_DISABLE))
            balance_milli = int(sub.milli_credit_balance) if sub is not None else 0
            wallet_exhausted = sub is not None and sub.status != "suspended" and (
                (limit_milli == 0 and sub.status == "degraded") or balance_milli < 0
                or (balance_milli == 0 and self._wallet_has_activity(account_id))
            )
        except Exception as exc:
            if self._mode != "shadow":
                raise
            logger.warning("Shadow quota evaluation failed for account %r: %s", account_id, exc)
            return QuotaDecision(
                action="allow", mode=self._mode, account_id=account_id, meter_key=meter_key,
                reason="quota_unavailable",
            )

        webhook_url = sub.webhook_url if sub is not None else ""

        usage_pct = (used_milli / limit_milli * 100.0) if limit_milli > 0 else 0.0
        warning = limit_milli > 0 and usage_pct >= alert_pct
        exceeded = (limit_milli > 0 and used_milli >= limit_milli) or (
            sub is not None and sub.status == "suspended"
        ) or wallet_exhausted

        action = "allow"
        degraded_flags: dict[str, bool] = {}
        reason = "within_quota"
        http_status = 200

        if self._mode == "shadow":
            reason = "shadow_mode"
        elif exceeded:
            if sub is not None and sub.status == "suspended":
                action = "reject"
                reason = "account_suspended"
                http_status = 402
            elif overage_action == "reject":
                action = "reject"
                reason = "credit_quota_exceeded"
                http_status = reject_status
            else:
                action = "degrade"
                degraded_flags = dict.fromkeys(degraded_disable, False)
                reason = "credit_quota_degraded"
                http_status = 200
        elif warning:
            reason = "credit_quota_warning"

        decision = QuotaDecision(
            action=action,
            mode=self._mode,
            account_id=account_id,
            meter_key=meter_key,
            used_milli_credits=used_milli,
            limit_milli_credits=limit_milli,
            balance_milli_credits=balance_milli,
            usage_pct=usage_pct,
            warning=warning,
            degraded_flags=degraded_flags,
            reason=reason,
            http_status=http_status,
            alert_threshold_pct=alert_pct,
            overage_action=overage_action,
        )

        if self._cache_ttl_sec > 0:
            with self._lock:
                self._cache[account_id] = (now_mono + self._cache_ttl_sec, decision)

        if self._mode == "enforce":
            if action == "reject":
                self._emit_alert_once(account_id, EVENT_QUOTA_EXCEEDED, decision, webhook_url)
            elif action == "degrade":
                self._emit_alert_once(account_id, EVENT_QUOTA_DEGRADED, decision, webhook_url)
            elif warning:
                self._emit_alert_once(account_id, EVENT_QUOTA_WARNING, decision, webhook_url)

        return decision

    def check(self, account_id: str, meter_key: str = "") -> QuotaDecision:
        """Evaluate quota and raise :class:`QuotaExceededError` if rejected under enforce mode."""
        decision = self.evaluate(account_id, meter_key)
        if decision.action == "reject":
            raise QuotaExceededError(
                f"Credit quota exceeded for account {account_id!r} ({decision.reason})",
                decision=decision,
                http_status=decision.http_status,
            )
        if decision.warning:
            record_quota_warning(
                f"usage_pct={decision.usage_pct:.1f}; action={decision.action}; mode={decision.mode}"
            )
        return decision
