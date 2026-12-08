"""Core domain models and fixed-point arithmetic primitives for Memory Credits billing.

All customer-facing credits are stored as integer ``milli_credits``
(``1 Credit = 1000 milli_credits``) and all internal provider costs are stored
as integer ``micros`` (``1 USD/CNY = 1_000_000 micros``) to eliminate floating
point rounding drift across aggregation, ledger accounting, and reconciliation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

MILLI_CREDITS_PER_CREDIT = 1000
MICROS_PER_UNIT = 1_000_000


class MeterKey:
    """Canonical customer-facing credit meter keys."""

    OP_MEMORY_WRITE = "op.memory.write"
    OP_MEMORY_COMPACT = "op.memory.compact"
    OP_MEMORY_SEARCH = "op.memory.search"
    OP_MEMORY_READ = "op.memory.read"
    OP_MEMORY_DELETE = "op.memory.delete"
    OP_TRACE_INGEST = "op.trace.ingest"
    OP_SKILL_SEDIMENT = "op.skill.sediment"
    STORAGE_MEMORY = "storage.memory"
    STORAGE_VECTOR = "storage.vector"
    STORAGE_TRACE = "storage.trace"

    ALL: tuple[str, ...] = (
        OP_MEMORY_WRITE,
        OP_MEMORY_COMPACT,
        OP_MEMORY_SEARCH,
        OP_MEMORY_READ,
        OP_MEMORY_DELETE,
        OP_TRACE_INGEST,
        OP_SKILL_SEDIMENT,
        STORAGE_MEMORY,
        STORAGE_VECTOR,
        STORAGE_TRACE,
    )

    STORAGE_METERS: frozenset[str] = frozenset(
        {STORAGE_MEMORY, STORAGE_VECTOR, STORAGE_TRACE}
    )

    QUOTA_EXEMPT_METERS: frozenset[str] = frozenset({OP_MEMORY_DELETE})


class TokenKind:
    """Canonical internal provider token classes (ROOT dark-ledger only)."""

    LLM_INPUT = "llm_input"
    LLM_OUTPUT = "llm_output"
    LLM_CACHE_READ = "llm_cache_read"
    LLM_CACHE_WRITE = "llm_cache_write"
    EMBED = "embed"

    ALL: tuple[str, ...] = (
        LLM_INPUT,
        LLM_OUTPUT,
        LLM_CACHE_READ,
        LLM_CACHE_WRITE,
        EMBED,
    )

    METER_BY_KIND: dict[str, str] = {
        LLM_INPUT: "internal.llm.input_tokens",
        LLM_OUTPUT: "internal.llm.output_tokens",
        LLM_CACHE_READ: "internal.llm.cache_read_tokens",
        LLM_CACHE_WRITE: "internal.llm.cache_write_tokens",
        EMBED: "internal.embed.tokens",
    }


def utc_now() -> datetime:
    return datetime.now(UTC)


def ensure_utc(value: datetime | str | None) -> datetime:
    if value is None:
        return utc_now()
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    else:
        parsed = value
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def iso_utc(value: datetime | str | None = None) -> str:
    return ensure_utc(value).isoformat().replace("+00:00", "Z")


def milli_credits_to_credits(milli_credits: int) -> float:
    """Convert fixed-point milli-credits to display Credits."""
    return round(int(milli_credits) / MILLI_CREDITS_PER_CREDIT, 3)


def validate_milli_credits(value: Any, *, field: str = "milli_credits") -> int:
    if type(value) is not int:
        raise ValueError(f"{field} must be an integer")
    if not -(2**63) <= value < 2**63:
        raise ValueError(f"{field} must fit in the signed BIGINT milli-credit range")
    return value


def credits_to_milli_credits(credits: int | float | Decimal | str) -> int:
    """Convert display Credits to fixed-point milli-credits (exact half-away-from-zero)."""
    if isinstance(credits, bool) or not isinstance(credits, (int, float, Decimal, str)):
        raise ValueError("credits must be a decimal amount")
    max_digits = 128
    if isinstance(credits, str) and len(credits) > max_digits:
        raise ValueError("credits amount is too long")
    if isinstance(credits, int) and credits.bit_length() > 63:
        raise ValueError("credits are outside the signed BIGINT milli-credit range")
    try:
        dec = credits if isinstance(credits, Decimal) else Decimal(str(credits))
    except InvalidOperation as exc:
        raise ValueError("credits must be a decimal amount") from exc
    if not dec.is_finite():
        raise ValueError("credits must be finite")
    sign, digits, exp = dec.as_tuple()
    if len(digits) > max_digits:
        raise ValueError("credits amount is too long")
    point = len(digits) + exp + 3
    if dec.is_zero() or point < 0:
        return 0
    if point > 19:
        raise ValueError("credits are outside the signed BIGINT milli-credit range")
    magnitude = 0
    for digit in digits[:point]:
        magnitude = magnitude * 10 + digit
    if point >= len(digits):
        magnitude *= 10 ** (point - len(digits))
    elif digits[point] >= 5:
        magnitude += 1
    milli_credits = -magnitude if sign else magnitude
    return validate_milli_credits(milli_credits, field="credits")


def micros_to_amount(micros: int) -> float:
    return round(int(micros) / MICROS_PER_UNIT, 6)


def _require_int(value: Any, name: str, *, min_value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < min_value:
        raise ValueError(f"{name} must be an integer >= {min_value}, got {value!r}")
    return value


def ceil_div(numerator: int, denominator: int) -> int:
    if isinstance(numerator, bool) or not isinstance(numerator, int):
        raise ValueError("numerator must be an integer")
    _require_int(denominator, "denominator", min_value=1)
    return 0 if numerator <= 0 else (numerator + denominator - 1) // denominator


@dataclass(frozen=True)
class BillingConfig:
    """Runtime configuration for the Memory Credits billing subsystem."""

    enabled: bool = False
    storage_backend: str = "auto"  # "auto" | "sql" | "agfs"
    rate_card_path: str | None = None
    flush_interval_ms: int = 1000
    flush_batch_size: int = 200
    queue_max_size: int = 50000
    wal_fallback_dir: str = "./billing_wal"
    storage_snapshot_enabled: bool = True
    storage_snapshot_interval_sec: int = 3600
    quota_enforcement_mode: str = "shadow"  # "shadow" | "enforce"
    quota_cache_ttl_sec: int = 15
    webhook_url: str = ""
    webhook_secret: str = ""

    @classmethod
    def from_ogmem_config(cls, cfg: Any) -> BillingConfig:
        signing_key = getattr(cfg, "billing_webhook_signing_key", None)
        webhook_secret = (
            signing_key if signing_key is not None else getattr(cfg, "billing_webhook_secret", "")
        )
        return cls(
            enabled=bool(getattr(cfg, "billing_enabled", False)),
            storage_backend=str(getattr(cfg, "billing_storage_backend", "auto") or "auto").lower(),
            rate_card_path=getattr(cfg, "billing_rate_card_path", None),
            flush_interval_ms=int(getattr(cfg, "billing_flush_interval_ms", 1000)),
            flush_batch_size=int(getattr(cfg, "billing_flush_batch_size", 200)),
            queue_max_size=int(getattr(cfg, "billing_queue_max_size", 50000)),
            wal_fallback_dir=str(getattr(cfg, "billing_wal_fallback_dir", "./billing_wal")),
            storage_snapshot_enabled=bool(getattr(cfg, "billing_storage_snapshot_enabled", True)),
            storage_snapshot_interval_sec=int(
                getattr(cfg, "billing_storage_snapshot_interval_sec", 3600)
            ),
            quota_enforcement_mode=str(
                getattr(cfg, "billing_quota_enforcement_mode", "shadow") or "shadow"
            ).lower(),
            quota_cache_ttl_sec=int(getattr(cfg, "billing_quota_cache_ttl_sec", 15)),
            webhook_url=str(getattr(cfg, "billing_webhook_url", "") or ""),
            webhook_secret=str(webhook_secret or ""),
        )


def validate_rate_governance(label: Any, quota_exempt: Any) -> None:
    if label is not None and (
        not isinstance(label, str) or not label.strip() or len(label) > 128 or not label.isprintable()
    ):
        raise ValueError("label must contain 1 to 128 printable characters")
    if quota_exempt is not None and type(quota_exempt) is not bool:
        raise ValueError("quota_exempt must be a boolean")


@dataclass(frozen=True)
class RateCardRule:
    """Versioned pricing rule for customer credits or internal provider cost."""

    rate_card_id: str
    version: int
    card_kind: str  # "credit_rule" | "internal_cost"
    meter_key: str
    match_provider: str = "*"  # For credit_rule: billing_mode ("managed"|"byok"|"*")
    match_model: str = "*"  # For credit_rule: sub_operation (e.g. "prefetch","assess","*")
    base_milli_credits: int = 0
    unit_step: int = 1
    step_milli_credits: int = 0
    internal_cost_micros: int = 0
    currency: str = "USD"
    effective_from: datetime = field(default_factory=utc_now)
    effective_to: datetime | None = None
    metric: str | None = None
    label: str | None = None
    quota_exempt: bool | None = None
    pricing_version: int | None = None

    def __post_init__(self) -> None:
        _require_int(self.unit_step, "unit_step", min_value=1)
        _require_int(self.base_milli_credits, "base_milli_credits", min_value=0)
        _require_int(self.step_milli_credits, "step_milli_credits", min_value=0)
        _require_int(self.internal_cost_micros, "internal_cost_micros", min_value=0)
        if self.metric is not None and self.metric not in {"calls", "chars", "duration_ms", "events"}:
            raise ValueError("unsupported versioned billing metric")
        if self.metric is not None and self.meter_key == MeterKey.OP_TRACE_INGEST and self.metric != "events":
            raise ValueError("trace ingestion is measured in events")
        validate_rate_governance(self.label, self.quota_exempt)
        if self.pricing_version is not None:
            _require_int(self.pricing_version, "pricing_version", min_value=1)
        if self.card_kind != "credit_rule" and (self.label is not None or self.quota_exempt is not None):
            raise ValueError("capability policy requires a credit rule")

    def to_dict(self, *, stored: bool = False) -> dict[str, Any]:
        return {
            "rate_card_id": self.rate_card_id, "version": int(self.version),
            "card_kind": self.card_kind, "meter_key": self.meter_key,
            "match_provider": self.match_provider, "match_model": self.match_model,
            "base_milli_credits": int(self.base_milli_credits),
            "base_credits": milli_credits_to_credits(self.base_milli_credits),
            "unit_step": int(self.unit_step),
            "step_milli_credits": int(self.step_milli_credits),
            "step_credits": milli_credits_to_credits(self.step_milli_credits),
            "internal_cost_micros": int(self.internal_cost_micros), "currency": self.currency,
            "effective_from": iso_utc(self.effective_from),
            "effective_to": iso_utc(self.effective_to) if self.effective_to else None,
            "metric": self.metric, "label": self.label, "quota_exempt": self.quota_exempt,
            **({"pricing_version": self.pricing_version} if stored and self.pricing_version is not None else {}),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, stored: bool = False) -> RateCardRule:
        return cls(
            rate_card_id=str(data.get("rate_card_id") or "default"),
            version=_require_int(data.get("version", 1), "version", min_value=1),
            card_kind=str(data["card_kind"]), meter_key=str(data["meter_key"]),
            match_provider=str(data.get("match_provider") or "*"),
            match_model=str(data.get("match_model") or "*"),
            base_milli_credits=_require_int(data.get("base_milli_credits", 0), "base_milli_credits", min_value=0),
            unit_step=_require_int(data.get("unit_step", 1), "unit_step", min_value=1),
            step_milli_credits=_require_int(data.get("step_milli_credits", 0), "step_milli_credits", min_value=0),
            internal_cost_micros=_require_int(data.get("internal_cost_micros", 0), "internal_cost_micros", min_value=0),
            currency=str(data.get("currency") or "USD"),
            effective_from=ensure_utc(data.get("effective_from")),
            effective_to=ensure_utc(data["effective_to"]) if data.get("effective_to") else None,
            metric=data.get("metric"), label=data.get("label"), quota_exempt=data.get("quota_exempt"),
            pricing_version=data.get("pricing_version") if stored else None,
        )


class RateCardPublicationExpiredError(ValueError):
    def __init__(self, version: int, expired_rule_count: int) -> None:
        super().__init__("rate card batch's effective window elapsed before publication")
        self.version = version
        self.expired_rule_count = expired_rule_count


@dataclass(frozen=True)
class CreditUsageEvent:
    """Customer-facing credit usage event (public ledger — never holds model/token details)."""

    account_id: str
    stage: str
    meter_key: str
    milli_credits: int
    idempotency_key: str
    event_id: str = field(default_factory=lambda: str(uuid4()))
    occurred_at: datetime = field(default_factory=utc_now)
    user_id: str = ""
    agent_id: str = ""
    session_id: str = ""
    trace_id: str = ""
    transport: str = "http"
    billing_mode: str = "managed"
    input_units: int = 0
    unit_name: str = "call"
    rate_card_version: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id, "idempotency_key": self.idempotency_key,
            "occurred_at": iso_utc(self.occurred_at), "account_id": self.account_id,
            "user_id": self.user_id, "agent_id": self.agent_id,
            "session_id": self.session_id, "trace_id": self.trace_id,
            "transport": self.transport, "stage": self.stage,
            "meter_key": self.meter_key, "billing_mode": self.billing_mode,
            "input_units": int(self.input_units), "unit_name": self.unit_name,
            "milli_credits": int(self.milli_credits),
            "credits": milli_credits_to_credits(self.milli_credits),
            "rate_card_version": int(self.rate_card_version),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CreditUsageEvent:
        return cls(
            event_id=str(data.get("event_id") or uuid4()),
            idempotency_key=str(data["idempotency_key"]),
            occurred_at=ensure_utc(data.get("occurred_at")),
            account_id=str(data["account_id"]), user_id=str(data.get("user_id") or ""),
            agent_id=str(data.get("agent_id") or ""), session_id=str(data.get("session_id") or ""),
            trace_id=str(data.get("trace_id") or ""), transport=str(data.get("transport") or "http"),
            stage=str(data["stage"]), meter_key=str(data["meter_key"]),
            billing_mode=str(data.get("billing_mode") or "managed"),
            input_units=int(data.get("input_units", 0)),
            unit_name=str(data.get("unit_name") or "call"),
            milli_credits=int(data.get("milli_credits", 0)),
            rate_card_version=int(data.get("rate_card_version", 1)),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True)
class InternalCostEvent:
    """Platform-internal provider token cost event (ROOT-only dark ledger)."""

    account_id: str
    stage: str
    token_kind: str
    tokens: int
    internal_cost_micros: int
    idempotency_key: str
    event_id: str = field(default_factory=lambda: str(uuid4()))
    occurred_at: datetime = field(default_factory=utc_now)
    user_id: str = ""
    agent_id: str = ""
    session_id: str = ""
    trace_id: str = ""
    provider: str = ""
    model: str = ""
    local_cache_hit: bool = False
    estimated: bool = False
    currency: str = "USD"
    rate_card_version: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id, "idempotency_key": self.idempotency_key,
            "occurred_at": iso_utc(self.occurred_at), "account_id": self.account_id,
            "user_id": self.user_id, "agent_id": self.agent_id,
            "session_id": self.session_id, "trace_id": self.trace_id,
            "stage": self.stage, "provider": self.provider, "model": self.model,
            "token_kind": self.token_kind, "tokens": int(self.tokens),
            "local_cache_hit": bool(self.local_cache_hit), "estimated": bool(self.estimated),
            "internal_cost_micros": int(self.internal_cost_micros),
            "internal_cost": micros_to_amount(self.internal_cost_micros),
            "currency": self.currency, "rate_card_version": int(self.rate_card_version),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InternalCostEvent:
        return cls(
            event_id=str(data.get("event_id") or uuid4()),
            idempotency_key=str(data["idempotency_key"]),
            occurred_at=ensure_utc(data.get("occurred_at")),
            account_id=str(data["account_id"]), user_id=str(data.get("user_id") or ""),
            agent_id=str(data.get("agent_id") or ""), session_id=str(data.get("session_id") or ""),
            trace_id=str(data.get("trace_id") or ""), stage=str(data.get("stage") or "unknown"),
            provider=str(data.get("provider") or ""), model=str(data.get("model") or ""),
            token_kind=str(data["token_kind"]), tokens=int(data.get("tokens", 0)),
            local_cache_hit=bool(data.get("local_cache_hit", False)),
            estimated=bool(data.get("estimated", False)),
            internal_cost_micros=int(data.get("internal_cost_micros", 0)),
            currency=str(data.get("currency") or "USD"),
            rate_card_version=int(data.get("rate_card_version", 1)),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True)
class StorageSnapshot:
    """Hourly storage inventory and credit accrual record per tenant resource type."""

    snapshot_hour: datetime
    account_id: str
    resource_type: str  # "memory_nodes" | "vector_index" | "archives" | "traces" | "skills"
    owner_space: str = "*"
    object_count: int = 0
    logical_bytes: int = 0
    estimated_index_bytes: int = 0
    milli_credits: int = 0
    created_at: datetime = field(default_factory=utc_now)

    @property
    def meter_key(self) -> str:
        if self.resource_type == "vector_index":
            return MeterKey.STORAGE_VECTOR
        if self.resource_type == "traces":
            return MeterKey.STORAGE_TRACE
        return MeterKey.STORAGE_MEMORY

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_hour": iso_utc(self.snapshot_hour), "account_id": self.account_id,
            "owner_space": self.owner_space, "resource_type": self.resource_type,
            "meter_key": self.meter_key, "object_count": int(self.object_count),
            "logical_bytes": int(self.logical_bytes),
            "estimated_index_bytes": int(self.estimated_index_bytes),
            "milli_credits": int(self.milli_credits),
            "credits": milli_credits_to_credits(self.milli_credits),
            "created_at": iso_utc(self.created_at),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StorageSnapshot:
        return cls(
            snapshot_hour=ensure_utc(data["snapshot_hour"]), account_id=str(data["account_id"]),
            owner_space=str(data.get("owner_space") or "*"), resource_type=str(data["resource_type"]),
            object_count=int(data.get("object_count", 0)), logical_bytes=int(data.get("logical_bytes", 0)),
            estimated_index_bytes=int(data.get("estimated_index_bytes", 0)),
            milli_credits=int(data.get("milli_credits", 0)), created_at=ensure_utc(data.get("created_at")),
        )


_QUOTA_INTEGER_RANGES = {
    "alert_threshold_pct": (0, 100),
    "monthly_milli_credits": (0, 2**63 - 1),
    "reject_http_status": (400, 499),
}


def _validate_quota_integer(name: str, value: Any) -> None:
    lower, upper = _QUOTA_INTEGER_RANGES[name]
    error = f"{name} must be an integer between {lower} and {upper}"
    if isinstance(value, str):
        try:
            value = int(value)
        except ValueError as exc:
            raise ValueError(error) from exc
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(error)


def validate_quota_policy(policy: dict[str, Any]) -> None:
    if not isinstance(policy, dict):
        raise ValueError("quota policy must be an object")
    for name in _QUOTA_INTEGER_RANGES:
        if (value := policy.get(name)) is not None:
            _validate_quota_integer(name, value)
    action = policy.get("overage_action")
    if action is not None and (not isinstance(action, str) or action.strip().lower() not in {"degrade", "reject"}):
        raise ValueError("overage_action must be degrade or reject")
    flags = policy.get("degraded_disable")
    if flags is not None and (
        not isinstance(flags, (list, tuple)) or any(not isinstance(flag, str) or not flag.strip() for flag in flags)
    ):
        raise ValueError("degraded_disable must be a list of non-empty strings")


@dataclass(frozen=True)
class BillingPlan:
    """Subscription plan definition with progressive quota protection policy."""

    plan_id: str
    name: str
    billing_mode: str = "managed"
    monthly_milli_credits: int = 0
    rate_card_id: str = "default"
    quota_policy: dict[str, Any] = field(default_factory=dict)
    is_active: bool = True
    created_at: datetime = field(default_factory=utc_now)

    def validate_quota(self) -> None:
        _validate_quota_integer("monthly_milli_credits", self.monthly_milli_credits)
        validate_quota_policy(self.quota_policy)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id, "name": self.name, "billing_mode": self.billing_mode,
            "monthly_milli_credits": int(self.monthly_milli_credits),
            "monthly_credits": milli_credits_to_credits(self.monthly_milli_credits),
            "rate_card_id": self.rate_card_id, "quota_policy": dict(self.quota_policy),
            "is_active": bool(self.is_active), "created_at": iso_utc(self.created_at),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BillingPlan:
        return cls(
            plan_id=str(data["plan_id"]), name=str(data["name"]),
            billing_mode=str(data.get("billing_mode") or "managed"),
            monthly_milli_credits=int(data.get("monthly_milli_credits", 0)),
            rate_card_id=str(data.get("rate_card_id") or "default"),
            quota_policy=dict(data.get("quota_policy") or {}),
            is_active=bool(data.get("is_active", True)), created_at=ensure_utc(data.get("created_at")),
        )


@dataclass(frozen=True)
class AccountSubscription:
    """Per-account billing subscription and credit wallet state (1:1 with cp_accounts)."""

    account_id: str
    plan_id: str = "free"
    billing_mode: str = "managed"
    status: str = "active"  # "active" | "degraded" | "suspended"
    milli_credit_balance: int = 0
    alert_threshold_pct: int = 80
    quota_overrides: dict[str, Any] = field(default_factory=dict)
    webhook_url: str = ""
    updated_at: datetime = field(default_factory=utc_now)

    def validate_quota(self) -> None:
        validate_milli_credits(self.milli_credit_balance, field="milli_credit_balance")
        _validate_quota_integer("alert_threshold_pct", self.alert_threshold_pct)
        validate_quota_policy(self.quota_overrides)

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id, "plan_id": self.plan_id,
            "billing_mode": self.billing_mode, "status": self.status,
            "milli_credit_balance": int(self.milli_credit_balance),
            "credit_balance": milli_credits_to_credits(self.milli_credit_balance),
            "alert_threshold_pct": int(self.alert_threshold_pct),
            "quota_overrides": dict(self.quota_overrides),
            "webhook_url": self.webhook_url, "updated_at": iso_utc(self.updated_at),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AccountSubscription:
        return cls(
            account_id=str(data["account_id"]), plan_id=str(data.get("plan_id") or "free"),
            billing_mode=str(data.get("billing_mode") or "managed"),
            status=str(data.get("status") or "active"),
            milli_credit_balance=int(data.get("milli_credit_balance", 0)),
            alert_threshold_pct=int(data.get("alert_threshold_pct", 80)),
            quota_overrides=dict(data.get("quota_overrides") or {}),
            webhook_url=str(data.get("webhook_url") or ""), updated_at=ensure_utc(data.get("updated_at")),
        )


@dataclass(frozen=True)
class CreditLedgerEntry:
    """Immutable append-only credit balance adjustment entry."""

    account_id: str
    idempotency_key: str
    entry_type: str  # "grant" | "topup" | "deduct" | "refund" | "expire" | "adjust"
    delta_milli_credits: int
    balance_after: int = 0
    ledger_id: str = field(default_factory=lambda: str(uuid4()))
    ref_type: str = ""
    ref_id: str = ""
    note: str = ""
    created_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ledger_id": self.ledger_id, "account_id": self.account_id,
            "idempotency_key": self.idempotency_key, "entry_type": self.entry_type,
            "delta_milli_credits": int(self.delta_milli_credits),
            "delta_credits": milli_credits_to_credits(self.delta_milli_credits),
            "balance_after": int(self.balance_after),
            "balance_after_credits": milli_credits_to_credits(self.balance_after),
            "ref_type": self.ref_type, "ref_id": self.ref_id, "note": self.note,
            "created_at": iso_utc(self.created_at),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CreditLedgerEntry:
        return cls(
            ledger_id=str(data.get("ledger_id") or uuid4()), account_id=str(data["account_id"]),
            idempotency_key=str(data["idempotency_key"]), entry_type=str(data["entry_type"]),
            delta_milli_credits=int(data["delta_milli_credits"]),
            balance_after=int(data.get("balance_after", 0)),
            ref_type=str(data.get("ref_type") or ""), ref_id=str(data.get("ref_id") or ""),
            note=str(data.get("note") or ""), created_at=ensure_utc(data.get("created_at")),
        )


@dataclass(frozen=True)
class QuotaDecision:
    """Outcome of a QuotaGuard pre-flight check."""

    action: str = "allow"  # "allow" | "degrade" | "reject"
    mode: str = "shadow"  # "shadow" | "enforce"
    account_id: str = ""
    meter_key: str = ""
    used_milli_credits: int = 0
    limit_milli_credits: int = 0
    balance_milli_credits: int = 0
    usage_pct: float = 0.0
    warning: bool = False
    degraded_flags: dict[str, bool] = field(default_factory=dict)
    reason: str = ""
    http_status: int = 200
    alert_threshold_pct: int | None = None
    overage_action: str | None = None

    def to_status_dict(self) -> dict[str, Any]:
        return {
            "action": self.action, "mode": self.mode, "warning": bool(self.warning),
            "degraded_flags": dict(self.degraded_flags), "reason": self.reason,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.to_status_dict(), "account_id": self.account_id,
            "meter_key": self.meter_key, "used_milli_credits": int(self.used_milli_credits),
            "used_credits": milli_credits_to_credits(self.used_milli_credits),
            "limit_milli_credits": int(self.limit_milli_credits),
            "limit_credits": milli_credits_to_credits(self.limit_milli_credits),
            "balance_milli_credits": int(self.balance_milli_credits),
            "balance_credits": milli_credits_to_credits(self.balance_milli_credits),
            "usage_pct": round(float(self.usage_pct), 2),
        }


class QuotaExceededError(Exception):
    """Raised when QuotaGuard rejects an operation under enforce mode."""

    def __init__(
        self,
        message: str,
        *,
        decision: QuotaDecision,
        http_status: int | None = None,
        error_code: str = "QUOTA_EXCEEDED",
    ) -> None:
        super().__init__(message)
        self.decision = decision
        raw_status = http_status if http_status is not None else decision.http_status
        self.http_status = (
            raw_status
            if isinstance(raw_status, int) and not isinstance(raw_status, bool) and raw_status >= 400
            else 402
        )
        self.error_code = error_code
