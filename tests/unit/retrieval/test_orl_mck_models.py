"""Unit tests for ORL-MCK configuration, residual trace, and task state models."""

from __future__ import annotations

import array
import importlib.util
import inspect
import math
import subprocess
import sys
from dataclasses import MISSING, FrozenInstanceError, fields, replace
from pathlib import Path
from typing import get_type_hints

import numpy as np
import pytest

from retrieval.orl_mck import ORLMCKConfig, ResidualTrace, TaskState
from retrieval.orl_mck.models import BannedEmbeddingsInput, EmbeddingInput


def _raises(pattern, func, /, *args, **kwargs):
    with pytest.raises(ValueError, match=pattern):
        func(*args, **kwargs)


class MutableFloat(float): ...
class MutableInt(int): ...
class SubList(list): ...
class SubTuple(tuple): ...


@pytest.mark.parametrize("model", [TaskState, ORLMCKConfig])
def test_init_matches_dataclass_fields(model):
    mode_derived = {"density_exponent", "hard_token_cap", "similarity_redundancy_floor"} if model is ORLMCKConfig else set()
    parameters = inspect.signature(model.__init__).parameters
    expected = [
        (item.name, None if item.name in mode_derived else (inspect.Parameter.empty if item.default is MISSING else item.default))
        for item in fields(model) if item.init
    ]
    assert [(name, param.default) for name, param in parameters.items() if name != "self"] == expected


def test_config_replace_preserves_resolved_values():
    cfg = ORLMCKConfig(mode="workflow")
    updated = replace(cfg, mode="companion")
    assert (updated.density_exponent, updated.hard_token_cap, updated.similarity_redundancy_floor) == (
        cfg.density_exponent, cfg.hard_token_cap, cfg.similarity_redundancy_floor,
    )


def test_config_mode_defaults_and_from_mapping():
    assert ORLMCKConfig.hard_token_cap - 100 == 3100
    assert math.isclose(2.0 ** ORLMCKConfig.density_exponent, 2.0 ** 0.45)
    assert 0.5 < ORLMCKConfig.similarity_redundancy_floor
    for cfg, exponent, cap, floor in (
        (ORLMCKConfig(), 0.45, 3200, 0.78),
        (ORLMCKConfig(mode="workflow"), 0.60, 2400, 0.56),
    ):
        assert cfg.density_exponent == exponent
        assert cfg.hard_token_cap == cap
        assert cfg.similarity_redundancy_floor == floor

    mapped = ORLMCKConfig.from_mapping({
        "mode": "workflow",
        "retrieval_and_graph": {"ppr_alpha": 0.25, "ppr_steps": 3},
        "online_value_function": {"prior_precision_lambda0": 8.0},
        "submodular_knapsack": {"max_tokens": 90, "ignored_key": 999},
        "credit_and_rls_update": {"rls_forgetting_nu": 0.98},
    })
    assert mapped == ORLMCKConfig(mode="workflow", ppr_alpha=0.25, ppr_steps=3, prior_ridge_lambda0=8.0,
                              antipattern_max_tokens=90, forgetting_factor=0.98)


    for limit in (0, 120):
        cfg = ORLMCKConfig.from_mapping({"antipattern_max_tokens": limit, "submodular_knapsack": {"max_tokens": 90}})
        assert cfg.antipattern_max_tokens == limit


@pytest.mark.parametrize("name,value", [
    ("mode", "invalid"), ("mode", np.array(["companion"])), ("low_drift_delta_threshold", -0.01),
    ("low_drift_delta_threshold", float("nan")), ("low_drift_delta_threshold", float("inf")),
    ("low_drift_delta_threshold", True), ("cosine_floor", -0.1), ("cosine_floor", 1.0),
    ("sibling_redundancy", 1.1), ("max_unit_tokens", 0), ("dilution_cost_per_token", -0.001),
    ("similarity_redundancy_floor", 1.0), ("page_tokens", 94), ("min_effective_cost", 0),
    ("initial_pool_size", 0), ("initial_pool_size", 101), ("density_exponent", 0.0),
    ("density_exponent", 1.1), ("redundancy_days", 0.0), ("redundancy_days", -2.0),
    ("redundancy_days", float("nan")), ("ppr_steps", -1), ("profile_pin_tokens", -1),
    ("hard_token_cap", -1), ("hard_token_cap", 0), ("antipattern_max_tokens", -1),
    ("antipattern_min_trials", -1), ("max_residual_traces_per_node", -1), ("prior_ridge_lambda0", 0),
    ("linucb_alpha", -0.1), ("context_dilution_cost_per_100tok", -0.1), ("facility_coverage_weight", -0.1),
    ("antipattern_value_ceiling", 0.1), ("unused_slot_penalty", 0.1), ("confidence_similarity", 1.1),
    ("confidence_lexical", -0.1), ("antipattern_min_similarity", 1.1), ("discount_gamma", 1.1),
    ("min_adoption_weight", -0.1), ("forgetting_factor", 0), ("forgetting_factor", -0.1),
    ("forgetting_factor", 1.1), ("residual_temperature", 0), ("residual_temperature", -0.5),
    ("residual_temperature", math.inf), ("ppr_alpha", -0.1), ("ppr_alpha", 1.1),
    ("min_hard_anchor_cov", -0.1), ("ban_proto_threshold", 1.2),
])
def test_config_rejects_invalid_values(name, value):
    _raises(None, ORLMCKConfig, **{name: value})


@pytest.mark.parametrize("name", [
    "confidence_similarity", "confidence_lexical", "antipattern_min_similarity",
    "ppr_alpha", "min_hard_anchor_cov", "ban_proto_threshold", "sibling_redundancy",
    "discount_gamma", "min_adoption_weight", "low_drift_delta_threshold", "facility_coverage_weight",
])
def test_config_unit_interval(name):
    for value in (0.0, 1.0):
        assert getattr(ORLMCKConfig(**{name: value}), name) == value
    for value in (-0.1, 1.1, 1.2):
        _raises(name, ORLMCKConfig, **{name: value})


@pytest.mark.parametrize(("name", "value"), [
    ("retrieval_and_graph", False), ("submodular_knapsack", ""),
    ("online_value_function", []), ("credit_and_rls_update", 0),
])
def test_config_mapping_types(name, value):
    _raises(f"{name} must be a mapping", ORLMCKConfig.from_mapping, {name: value})
    _raises("values must be a mapping", ORLMCKConfig.from_mapping, value)
    assert ORLMCKConfig.from_mapping({name: None}) == ORLMCKConfig.from_mapping(None) == ORLMCKConfig()


@pytest.mark.parametrize("name", [
    "initial_pool_size", "profile_pin_tokens", "min_effective_cost", "ppr_steps", "hard_token_cap",
    "max_unit_tokens", "page_tokens", "antipattern_max_tokens", "antipattern_min_trials", "max_residual_traces_per_node",
])
def test_config_requires_integer_counts_and_tokens(name):
    for value in (True, False, 10.5 if name == "initial_pool_size" else 100.5, 100.0):
        _raises(name, ORLMCKConfig, **{name: value})


@pytest.mark.parametrize("factor", [1.0, 1e-6])
def test_config_scale_and_budget_boundaries(factor):
    cfg = ORLMCKConfig(
        low_drift_delta_threshold=0.0, ppr_steps=0, ppr_alpha=0.0, forgetting_factor=factor,
        residual_temperature=1e-6, hard_token_cap=1, profile_pin_tokens=0,
        antipattern_max_tokens=0, max_residual_traces_per_node=0,
    )
    assert (cfg.forgetting_factor, cfg.residual_temperature, cfg.hard_token_cap) == (factor, 1e-6, 1)
    assert (cfg.low_drift_delta_threshold, cfg.ppr_steps, cfg.ppr_alpha) == (0.0, 0, 0.0)


@pytest.mark.parametrize("name,value", [
    ("query", ["q"]), ("tool_error_context", []), ("visible_text", []), ("active_text", []),
    ("current_action", []), ("last_tool_error", 0), ("is_temporal", "true"),
])
def test_task_state_scalar_types(name, value):
    _raises(name, replace, TaskState("q", ()), **{name: value})


def test_task_state_and_residual_trace_snapshots():
    vector = [1.0, 0.0]
    banned = [vector]
    trace = ResidualTrace(vector, 0.25, step=3)
    state = TaskState("find notes", vector, vector, current_action="read", banned_embeddings=banned)
    vector.clear()
    banned.clear()

    def check_tuple(v: tuple[float, ...]) -> None:
        assert isinstance(v, tuple) and v == (1.0, 0.0)

    assert isinstance(state.banned_embeddings, tuple)
    for model in (trace, state):
        check_tuple(model.query_embedding)
        with pytest.raises(FrozenInstanceError):
            setattr(model, "query_embedding", ())
    assert replace(TaskState("q", ()), query_embedding=state.query_embedding) in {TaskState("q", [1, 0])}
    assert trace in {ResidualTrace((1.0, 0.0), 0.25, 3)}
    assert state.query_embedding is state.previous_query_embedding is state.banned_embeddings[0]
    assert state.last_tool_error is False and state.is_temporal is None
    assert TaskState("q", []) == TaskState("q", ())


def test_embedding_annotations():
    for model, vector, banned in (
        (TaskState, tuple[float, ...], tuple[tuple[float, ...], ...]),
        (TaskState.__init__, EmbeddingInput, BannedEmbeddingsInput),
    ):
        hints = get_type_hints(model)
        assert hints["query_embedding"] == hints["previous_query_embedding"] == vector
        assert hints["banned_embeddings"] == banned
    assert get_type_hints(ResidualTrace)["query_embedding"] == tuple[float, ...]
    assert get_type_hints(ResidualTrace.__init__)["query_embedding"] == EmbeddingInput


@pytest.mark.skipif(importlib.util.find_spec("mypy") is None, reason="requires mypy")
def test_model_static_type_contract(tmp_path):
    root = Path(__file__).resolve().parents[3]

    def check(code):
        source = "from retrieval.orl_mck import ResidualTrace, TaskState\n" + code
        return subprocess.run(
            [sys.executable, "-m", "mypy", "--no-incremental", "--cache-dir", str(tmp_path / "mypy"),
             "--no-error-summary", "-c", source],
            cwd=root, capture_output=True, text=True,
        )

    valid = check("""from dataclasses import replace
from retrieval.orl_mck import ORLMCKConfig
cls_budget: int = ORLMCKConfig.hard_token_cap - 100
cls_density: float = 2.0 ** ORLMCKConfig.density_exponent
cls_redundant: bool = 0.5 >= ORLMCKConfig.similarity_redundancy_floor
budget: int = ORLMCKConfig().hard_token_cap - 100
density: float = 2.0 ** ORLMCKConfig().density_exponent
redundant: bool = 0.5 >= ORLMCKConfig().similarity_redundancy_floor
cfg = ORLMCKConfig(hard_token_cap=None, density_exponent=None, similarity_redundancy_floor=None)
updated: ORLMCKConfig = replace(cfg, hard_token_cap=budget)
def takes_vec(v: tuple[float, ...]) -> tuple[float, ...]: return v
def takes_banned(v: tuple[tuple[float, ...], ...]) -> tuple[tuple[float, ...], ...]: return v
trace = ResidualTrace([1.0, 0.0], 0.1)
state = TaskState("q", [1, 0], [0.5, 0.5], banned_embeddings=[[1.0, 0.0]])
takes_vec(trace.query_embedding)
takes_vec(state.query_embedding)
takes_vec(state.previous_query_embedding)
takes_banned(state.banned_embeddings)
""")
    assert valid.returncode == 0, valid.stdout + valid.stderr
    invalid = check("""import array
v = array.array("d", [1.0, 0.0])
ResidualTrace(v, 0.1)
TaskState("q", v)
""")
    assert invalid.returncode == 1 and invalid.stdout.count("[arg-type]") == 2, invalid.stdout + invalid.stderr


@pytest.mark.parametrize("vector", [[1, 0], [1.0, 0.0], (1.0, 0.0)])
def test_embedding_snapshots(vector):
    for banned in ([vector], (vector,)):
        state = TaskState("q", vector, vector, banned_embeddings=banned)
        assert ResidualTrace(vector, 0.1).query_embedding == state.query_embedding == (1.0, 0.0)
        assert state.banned_embeddings == (state.previous_query_embedding,) == ((1.0, 0.0),)


@pytest.mark.parametrize("bad", [
    {(1.0,): (2.0,)}, {}, "", "abc", None, b"", range(3), range(2**25),
    memoryview(b"abcd").cast("B", shape=(2, 2)), array.array("d", [1.0, 0.0]), SubList(), SubTuple(),
])
def test_embedding_containers(bad):
    _raises("query_embedding must be a list or tuple", ResidualTrace, bad, 0.1)
    _raises("query_embedding must be a list or tuple", TaskState, "q", bad)
    _raises("previous_query_embedding must be a list or tuple", TaskState, "q", (), bad)
    _raises("banned_embeddings must be a list or tuple", TaskState, "q", (), banned_embeddings=bad)
    _raises("banned_embeddings must be a list or tuple", TaskState, "q", (), banned_embeddings=[bad])


@pytest.mark.parametrize("bad", [True, "1", math.nan, math.inf, -math.inf, MutableFloat(0.5), MutableInt(1), 10**400])
def test_numeric_and_step_validation(bad):
    _raises("query_embedding must be a finite number", ResidualTrace, [bad], 0.1)
    _raises("residual must be a finite number", ResidualTrace, (), bad)
    _raises("query_embedding must be a finite number", TaskState, "q", [bad])
    _raises("banned_embeddings must be a finite number", TaskState, "q", (), banned_embeddings=([bad],))
    for step in (-1, True, 1.0):
        _raises("step must be a non-negative integer", ResidualTrace, (), 0.1, step=step)
