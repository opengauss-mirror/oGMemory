# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Lightweight structured trace for the retrieval pipeline."""

from __future__ import annotations

import time
import uuid
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass
class StageTrace:
    stage: str
    elapsed_ms: float = 0.0
    input_count: int = 0
    output_count: int = 0
    warnings: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "stage": self.stage,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "input_count": self.input_count,
            "output_count": self.output_count,
            "warnings": list(self.warnings),
            **({"metrics": self.metrics} if self.metrics else {}),
        }


@dataclass
class RetrievalTrace:
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    stages: list[StageTrace] = field(default_factory=list)
    total_ms: float = 0.0
    warnings: list[str] = field(default_factory=list)
    level_histogram: dict[str, int] = field(default_factory=dict)
    graph_expansion: dict = field(default_factory=dict)
    phase_metrics: dict = field(default_factory=dict)
    feedback: dict | None = field(default=None, repr=False, compare=False)

    def add_stage(self, stage: StageTrace) -> None:
        self.stages.append(stage)
        self.warnings.extend(stage.warnings)

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "stages": [s.to_dict() for s in self.stages],
            "total_ms": round(self.total_ms, 2),
            "warnings": list(self.warnings),
            "level_histogram": self.level_histogram,
            **({"graph_expansion": self.graph_expansion} if self.graph_expansion else {}),
            **({"phase_metrics": self.phase_metrics} if self.phase_metrics else {}),
        }


_SEARCH_SPANS: ContextVar[list[tuple[str, float, float]] | None] = ContextVar("search_spans", default=None)


@contextmanager
def collect_search_spans():
    parent = _SEARCH_SPANS.get()
    spans = []
    token = _SEARCH_SPANS.set(spans)
    try:
        yield spans
    finally:
        _SEARCH_SPANS.reset(token)
        if parent is not None:
            parent.extend(spans)


@contextmanager
def search_phase(name: str):
    spans = _SEARCH_SPANS.get()
    if spans is None:
        yield
        return
    start = time.monotonic()
    try:
        yield
    finally:
        spans.append((name, start, time.monotonic()))


def _wall_time_ms(spans, stages):
    intervals = sorted((start, end) for name, start, end in spans if name in stages)
    total, last_end = 0.0, 0.0
    for start, end in intervals:
        total += max(0.0, end - max(start, last_end))
        last_end = max(last_end, end)
    return total * 1000


def search_phase_metrics(spans) -> dict:
    phases = {
        "vector": ("vector",),
        "bm25": ("bm25",),
        "graph": ("graph_expansion", "graph_supplement"),
        "lexical_ready": ("lexical_ready",),
        "expand": ("hierarchical", "direct_retrieval"),
        "projection": ("projection",),
        "assembly": ("assembly",),
        "search_api": ("search_api",),
    }
    totals = {name + "_ms": _wall_time_ms(spans, stages) for name, stages in phases.items()}
    recall = phases["vector"] + phases["lexical_ready"] + phases["bm25"] + phases["graph"]
    totals["search_other_ms"] = max(0.0, totals["search_api_ms"] - _wall_time_ms(spans, recall))
    counts = Counter(name for name, _, _ in spans)
    totals["search_phase_calls"] = {name: sum(counts[stage] for stage in stages) for name, stages in phases.items()}
    return totals


class TraceTimer:
    def __init__(self, stage_name: str) -> None:
        self.trace = StageTrace(stage=stage_name)
        self._t0 = 0.0

    def __enter__(self) -> StageTrace:
        self._t0 = time.monotonic()
        return self.trace

    def __exit__(self, *_exc: object) -> None:
        end = time.monotonic()
        self.trace.elapsed_ms = (end - self._t0) * 1000
        spans = _SEARCH_SPANS.get()
        if spans is not None:
            spans.append((self.trace.stage, self._t0, end))
