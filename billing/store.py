"""Backend-agnostic BillingStore protocol and shared query/sanitization helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from billing.models import (
    AccountSubscription,
    BillingPlan,
    CreditLedgerEntry,
    CreditUsageEvent,
    InternalCostEvent,
    RateCardRule,
    StorageSnapshot,
    ensure_utc,
)
from billing.rate_edit import RateCardEdit

if TYPE_CHECKING:
    from billing.trace_state import TracePricer

# Fields strictly forbidden from any non-ROOT billing API response or export.
FORBIDDEN_CUSTOMER_KEYS: frozenset[str] = frozenset(
    {
        "internal_cost_micros", "internal_cost", "cost_micros", "cost_usd",
        "provider", "model", "models", "token_kind", "tokens",
        "input_tokens", "output_tokens", "cache_read", "cache_write",
        "prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens",
        "llm_tokens", "llm_input_tokens", "llm_output_tokens", "embed_tokens",
        "cache_read_tokens", "cache_write_tokens",
        "margin", "margin_pct", "gross_margin", "gross_margin_pct",
        "estimated_revenue_micros", "estimated_revenue",
    }
)

VALID_SUMMARY_GROUP_BY: frozenset[str] = frozenset({"meter", "stage", "user", "agent", "session"})
VALID_USAGE_GRANULARITIES: frozenset[str] = frozenset({"hour", "day", "raw"})
VALID_COST_MARGIN_GROUP_BY: frozenset[str] = frozenset({"account", "stage", "model"})


def floor_hour(dt: datetime) -> datetime:
    utc_dt = ensure_utc(dt)
    return utc_dt.replace(minute=0, second=0, microsecond=0)


def floor_day(dt: datetime) -> datetime:
    utc_dt = ensure_utc(dt)
    return utc_dt.replace(hour=0, minute=0, second=0, microsecond=0)


def current_month_window(now: datetime | None = None) -> tuple[datetime, datetime]:
    ref = ensure_utc(now) if now is not None else datetime.now(UTC)
    start = ref.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start, ref


def sanitize_customer_payload(payload: Any) -> Any:
    """Recursively strip any internal model/token/cost fields from customer responses."""
    if isinstance(payload, dict):
        return {
            key: sanitize_customer_payload(value)
            for key, value in payload.items()
            if str(key).lower() not in FORBIDDEN_CUSTOMER_KEYS
        }
    if isinstance(payload, list):
        return [sanitize_customer_payload(item) for item in payload]
    if isinstance(payload, tuple):
        return [sanitize_customer_payload(item) for item in payload]
    return payload


@runtime_checkable
class BillingStore(Protocol):
    """Unified persistence contract implemented by SQLBillingStore and AGFSBillingStore."""

    def write_credit_events(self, events: list[CreditUsageEvent]) -> int: ...

    def write_trace_events(
        self, account_id: str, trace_hashes: set[str], scope_keys: set[str], price: TracePricer,
    ) -> int: ...

    def write_internal_cost_events(self, events: list[InternalCostEvent]) -> int: ...

    def write_storage_snapshots(self, snapshots: list[StorageSnapshot]) -> int: ...

    def query_summary(
        self, account_id: str, *, user_id: str | None = None,
        start: datetime | None = None, end: datetime | None = None, group_by: str = "meter",
    ) -> dict[str, Any]: ...

    def query_usage(
        self, account_id: str, *, user_id: str | None = None,
        start: datetime | None = None, end: datetime | None = None,
        granularity: str = "day", limit: int = 100, cursor: str | None = None,
        meter_key: str | None = None, stage: str | None = None,
    ) -> dict[str, Any]: ...

    def query_storage(
        self, account_id: str, *, start: datetime | None = None, end: datetime | None = None,
    ) -> dict[str, Any]: ...

    def query_cost_margin(
        self, *, account_id: str | None = None, start: datetime | None = None,
        end: datetime | None = None, group_by: str = "account", credit_price_micros: int = 1000,
    ) -> dict[str, Any]: ...

    def list_rate_cards(
        self, rate_card_id: str | None = None, *, card_kind: str | None = None, active_only: bool = False,
    ) -> list[RateCardRule]: ...

    def get_rate_catalog_revision(self) -> str | int | None: ...

    def publish_rate_cards(
        self, rules: list[RateCardRule], *, preserve_version: bool = False, edit: RateCardEdit | None = None,
        audit: tuple[str, dict[str, Any]] | None = None,
    ) -> int: ...

    def list_rate_edit_audit(self, account_id: str) -> list[dict]: ...

    def reconcile_rollups(
        self, *, account_id: str | None = None, start: datetime | None = None, end: datetime | None = None,
    ) -> dict[str, Any]: ...

    def get_period_credit_usage(self, account_id: str, *, start: datetime, end: datetime) -> int: ...

    def list_known_accounts(self) -> list[str]: ...

    def upsert_plan(self, plan: BillingPlan, *, only_if_absent: bool = False) -> BillingPlan: ...

    def get_plan(self, plan_id: str) -> BillingPlan | None: ...

    def list_plans(self) -> list[BillingPlan]: ...

    def upsert_subscription(self, subscription: AccountSubscription) -> AccountSubscription: ...

    def get_subscription(self, account_id: str) -> AccountSubscription | None: ...

    def get_account_pricing_at(self, account_id: str, occurred_at: datetime) -> tuple[str, str] | None: ...

    def append_ledger_entry(self, entry: CreditLedgerEntry) -> tuple[CreditLedgerEntry, AccountSubscription]: ...

    def list_ledger_entries(
        self, account_id: str, *, limit: int = 100, cursor: str | None = None,
    ) -> dict[str, Any]: ...
