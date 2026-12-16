"""Data contracts for source-bound online memory selection."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any, cast

EmbeddingInput = list[float] | list[int] | tuple[float, ...]
BannedEmbeddingsInput = (
    list[EmbeddingInput]
    | list[list[float]]
    | list[list[int]]
    | list[tuple[float, ...]]
    | tuple[EmbeddingInput, ...]
)


def _check_finite(name: str, value: Any) -> None:
    if type(value) not in (int, float):
        raise ValueError(f"{name} must be a finite number")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be a finite number")


def _require_sequence(name: str, values: Any) -> list[Any] | tuple[Any, ...]:
    if type(values) not in (list, tuple):
        raise ValueError(f"{name} must be a list or tuple")
    return cast(list[Any] | tuple[Any, ...], values)


def _vector(
    name: str, values: EmbeddingInput, *, memo: dict[int, tuple[float, ...]] | None = None,
) -> tuple[float, ...]:
    if memo is not None and id(values) in memo:
        return memo[id(values)]
    vector = tuple(_require_sequence(name, values))
    for value in vector:
        _check_finite(name, value)
    if memo is not None:
        memo[id(values)] = vector
    return vector


def _check_step(step: int) -> None:
    if type(step) is not int or step < 0:
        raise ValueError("step must be a non-negative integer")


@dataclass(frozen=True)
class _ModeDefaults:
    density_exponent: float
    hard_token_cap: int
    similarity_redundancy_floor: float


_MODE_DEFAULTS: dict[str, _ModeDefaults] = {
    "companion": _ModeDefaults(density_exponent=0.45, hard_token_cap=3200, similarity_redundancy_floor=0.78),
    "workflow": _ModeDefaults(density_exponent=0.60, hard_token_cap=2400, similarity_redundancy_floor=0.56),
}


_DEFAULT_MODE = "companion"
_DEFAULT_MODE_VALUES = _MODE_DEFAULTS[_DEFAULT_MODE]


@dataclass(frozen=True, init=False)
class ORLMCKConfig:
    initial_pool_size: int = 100
    mode: str = _DEFAULT_MODE
    profile_pin_tokens: int = 300
    density_exponent: float = _DEFAULT_MODE_VALUES.density_exponent
    min_effective_cost: int = 80
    redundancy_days: float = 7.0
    confidence_similarity: float = 0.50
    confidence_lexical: float = 0.34
    ppr_alpha: float = 0.50
    ppr_steps: int = 2
    low_drift_delta_threshold: float = 0.12
    prior_ridge_lambda0: float = 5.0
    linucb_alpha: float = 0.08
    ban_proto_threshold: float = 0.68
    min_hard_anchor_cov: float = 0.50
    hard_token_cap: int = _DEFAULT_MODE_VALUES.hard_token_cap
    dilution_cost_per_token: float = 0.00095
    max_unit_tokens: int = 750
    page_tokens: int = 200
    similarity_redundancy_floor: float = _DEFAULT_MODE_VALUES.similarity_redundancy_floor
    sibling_redundancy: float = 0.78
    cosine_floor: float = 0.26
    context_dilution_cost_per_100tok: float = 0.12
    facility_coverage_weight: float = 0.35
    antipattern_value_ceiling: float = -0.45
    antipattern_max_tokens: int = 60
    antipattern_min_similarity: float = 0.78
    antipattern_min_trials: int = 2
    discount_gamma: float = 0.90
    forgetting_factor: float = 0.995
    min_adoption_weight: float = 0.10
    unused_slot_penalty: float = -0.15
    max_residual_traces_per_node: int = 16
    residual_temperature: float = 0.10

    def __init__(
        self,
        initial_pool_size: int = initial_pool_size,
        mode: str = mode,
        profile_pin_tokens: int = profile_pin_tokens,
        density_exponent: float | None = None,
        min_effective_cost: int = min_effective_cost,
        redundancy_days: float = redundancy_days,
        confidence_similarity: float = confidence_similarity,
        confidence_lexical: float = confidence_lexical,
        ppr_alpha: float = ppr_alpha,
        ppr_steps: int = ppr_steps,
        low_drift_delta_threshold: float = low_drift_delta_threshold,
        prior_ridge_lambda0: float = prior_ridge_lambda0,
        linucb_alpha: float = linucb_alpha,
        ban_proto_threshold: float = ban_proto_threshold,
        min_hard_anchor_cov: float = min_hard_anchor_cov,
        hard_token_cap: int | None = None,
        dilution_cost_per_token: float = dilution_cost_per_token,
        max_unit_tokens: int = max_unit_tokens,
        page_tokens: int = page_tokens,
        similarity_redundancy_floor: float | None = None,
        sibling_redundancy: float = sibling_redundancy,
        cosine_floor: float = cosine_floor,
        context_dilution_cost_per_100tok: float = context_dilution_cost_per_100tok,
        facility_coverage_weight: float = facility_coverage_weight,
        antipattern_value_ceiling: float = antipattern_value_ceiling,
        antipattern_max_tokens: int = antipattern_max_tokens,
        antipattern_min_similarity: float = antipattern_min_similarity,
        antipattern_min_trials: int = antipattern_min_trials,
        discount_gamma: float = discount_gamma,
        forgetting_factor: float = forgetting_factor,
        min_adoption_weight: float = min_adoption_weight,
        unused_slot_penalty: float = unused_slot_penalty,
        max_residual_traces_per_node: int = max_residual_traces_per_node,
        residual_temperature: float = residual_temperature,
    ) -> None:
        values = locals()
        for item in fields(ORLMCKConfig):
            object.__setattr__(self, item.name, values[item.name])
        self.__post_init__()

    def __post_init__(self) -> None:
        defaults = _MODE_DEFAULTS.get(self.mode) if type(self.mode) is str else None
        if defaults is None:
            raise ValueError("mode must be companion or workflow")
        for attr in ("density_exponent", "hard_token_cap", "similarity_redundancy_floor"):
            if getattr(self, attr) is None:
                object.__setattr__(self, attr, getattr(defaults, attr))
        for field in fields(self):
            if field.name == "mode":
                continue
            _check_finite(field.name, getattr(self, field.name))
        for name, minimum in (
            ("initial_pool_size", 1), ("profile_pin_tokens", 0), ("min_effective_cost", 1),
            ("ppr_steps", 0), ("hard_token_cap", 1), ("max_unit_tokens", 1), ("page_tokens", 95),
            ("antipattern_max_tokens", 0), ("antipattern_min_trials", 0), ("max_residual_traces_per_node", 0),
        ):
            value = getattr(self, name)
            if type(value) is not int or value < minimum:
                raise ValueError(f"{name} must be an integer >= {minimum}")
        if self.initial_pool_size > 100:
            raise ValueError("initial_pool_size must be <= 100")
        for name in ("redundancy_days", "prior_ridge_lambda0", "residual_temperature"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        for name in ("linucb_alpha", "dilution_cost_per_token", "context_dilution_cost_per_100tok"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be non-negative")
        for name in ("antipattern_value_ceiling", "unused_slot_penalty"):
            if getattr(self, name) > 0:
                raise ValueError(f"{name} must be non-positive")
        for name in ("density_exponent", "forgetting_factor"):
            if not 0 < getattr(self, name) <= 1:
                raise ValueError(f"{name} must be in (0, 1]")
        for name in ("cosine_floor", "similarity_redundancy_floor"):
            if not 0 <= getattr(self, name) < 1:
                raise ValueError(f"{name} must be in [0, 1)")
        for name in (
            "ppr_alpha", "min_hard_anchor_cov", "ban_proto_threshold", "sibling_redundancy",
            "confidence_similarity", "confidence_lexical", "antipattern_min_similarity",
            "discount_gamma", "min_adoption_weight", "low_drift_delta_threshold", "facility_coverage_weight",
        ):
            if not 0.0 <= getattr(self, name) <= 1.0:
                raise ValueError(f"{name} must be in [0, 1]")

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any] | None = None) -> ORLMCKConfig:
        if values is None:
            return cls()
        if not isinstance(values, Mapping):
            raise ValueError("values must be a mapping")
        merged = dict(values)
        for name in ("retrieval_and_graph", "online_value_function", "submodular_knapsack", "credit_and_rls_update"):
            group = values.get(name)
            if group is None:
                continue
            if not isinstance(group, Mapping):
                raise ValueError(f"{name} must be a mapping")
            merged.update(group)
        for alias, field_name in (("prior_precision_lambda0", "prior_ridge_lambda0"),
                                  ("rls_forgetting_nu", "forgetting_factor")):
            if alias in merged:
                merged.setdefault(field_name, merged[alias])
        knapsack = values.get("submodular_knapsack")
        if knapsack is not None and "max_tokens" in knapsack:
            merged.setdefault("antipattern_max_tokens", knapsack["max_tokens"])
        allowed = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in merged.items() if key in allowed})


@dataclass(frozen=True, init=False)
class ResidualTrace:
    query_embedding: tuple[float, ...]
    residual: float
    step: int = 0

    def __init__(self, query_embedding: EmbeddingInput, residual: float, step: int = 0) -> None:
        _check_finite("residual", residual)
        _check_step(step)
        object.__setattr__(self, "query_embedding", _vector("query_embedding", query_embedding))
        object.__setattr__(self, "residual", residual)
        object.__setattr__(self, "step", step)


@dataclass(frozen=True, init=False)
class TaskState:
    query: str
    query_embedding: tuple[float, ...]
    previous_query_embedding: tuple[float, ...] = ()
    last_tool_error: bool = False
    is_temporal: bool | None = None
    tool_error_context: str = ""
    visible_text: str = ""
    active_text: str = ""
    current_action: str = ""
    banned_embeddings: tuple[tuple[float, ...], ...] = ()

    def __init__(
        self, query: str, query_embedding: EmbeddingInput,
        previous_query_embedding: EmbeddingInput = previous_query_embedding,
        last_tool_error: bool = last_tool_error,
        is_temporal: bool | None = is_temporal,
        tool_error_context: str = tool_error_context,
        visible_text: str = visible_text,
        active_text: str = active_text,
        current_action: str = current_action,
        banned_embeddings: BannedEmbeddingsInput = banned_embeddings,
    ) -> None:
        for name, text in (
            ("query", query), ("tool_error_context", tool_error_context), ("visible_text", visible_text),
            ("active_text", active_text), ("current_action", current_action),
        ):
            if type(text) is not str:
                raise ValueError(f"{name} must be a string")
            object.__setattr__(self, name, text)
        if type(last_tool_error) is not bool:
            raise ValueError("last_tool_error must be a boolean")
        if is_temporal is not None and type(is_temporal) is not bool:
            raise ValueError("is_temporal must be a boolean or None")
        object.__setattr__(self, "last_tool_error", last_tool_error)
        object.__setattr__(self, "is_temporal", is_temporal)
        memo: dict[int, tuple[float, ...]] = {}
        for name, vector in (("query_embedding", query_embedding), ("previous_query_embedding", previous_query_embedding)):
            object.__setattr__(self, name, _vector(name, vector, memo=memo))
        vectors = _require_sequence("banned_embeddings", banned_embeddings)
        banned = tuple(_vector("banned_embeddings", vec, memo=memo) for vec in vectors)
        object.__setattr__(self, "banned_embeddings", banned)
