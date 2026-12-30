# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Conservative equality for occurrence drafts before reconciliation."""

import json
from collections import defaultdict, deque
from dataclasses import asdict, replace

from core.models import CandidateMemory


def candidate_draft_fields(candidate: CandidateMemory) -> dict:
    """Preserve legacy serialization when optional internal partition identity is absent."""
    fields = asdict(candidate)
    from core.dreaming_evidence import EVIDENCE_INPUT, EVIDENCE_KEY
    from extraction.relation_proposals import KEY
    metadata = dict(fields.get("metadata") or {})
    for key in (KEY, EVIDENCE_INPUT, EVIDENCE_KEY):
        metadata.pop(key, None)
    fields["metadata"] = metadata
    fields.pop("node_reconciliation_role", None)
    fields.pop("node_reconciliation_group", None)
    for name in ("source_occurrence_id", "source_contexts", "node_draft_indices", "metadata"):
        if not fields.get(name):
            fields.pop(name, None)
    return fields


def occurrence_replay_fields(candidate: CandidateMemory, *, include_graph_annotations=False) -> dict:
    """Complete occurrence facts and partition identity used for exact replay."""
    fields = candidate_draft_fields(candidate)
    if not include_graph_annotations:
        metadata = dict(fields.get("metadata") or {})
        for key in ("update_activation", "update_activation_version"):
            metadata.pop(key, None)
        if metadata:
            fields["metadata"] = metadata
        else:
            fields.pop("metadata", None)
    for name in ("routing_key", "legacy_routing_key", "target_uri", "expected_version",
                 "confidence", "provenance_ids", "complete_occurrence_context", "write_operation_id",
                 "verified_routing_aliases", "verified_object_aliases"):
        fields.pop(name)
    return fields


def event_draft_signature(candidate: CandidateMemory) -> str:
    """Only confidence and source IDs may differ in an exact duplicate.

    A shared routing key is not evidence of a shared occurrence. Keep different
    bodies, occurrence fields and attribution for the later semantic review.
    """
    fields = candidate_draft_fields(candidate)
    fields.pop("confidence")
    fields.pop("provenance_ids")
    fields.pop("write_operation_id")
    return json.dumps(fields, ensure_ascii=False, sort_keys=True)


def merge_duplicate_event_sources(
    existing: CandidateMemory, candidate: CandidateMemory,
) -> CandidateMemory:
    """Merge evidence IDs for equal drafts without mutating either input."""
    from core.dreaming_evidence import evidence_metadata
    winner = candidate if candidate.confidence > existing.confidence else existing
    other = existing if winner is candidate else candidate
    return replace(winner, metadata=evidence_metadata(winner, other),
                   provenance_ids=list(dict.fromkeys([*existing.provenance_ids, *candidate.provenance_ids])))


def case_draft_signature(candidate: CandidateMemory) -> str:
    """Compare complete case outputs, excluding evidence and write bookkeeping."""
    fields = candidate_draft_fields(candidate)
    for name in ("confidence", "provenance_ids", "write_operation_id"):
        fields.pop(name, None)
    return json.dumps(fields, ensure_ascii=False, sort_keys=True)


def normalize_same_span_case_runs(
    first: list[CandidateMemory], second: list[CandidateMemory],
) -> list[CandidateMemory]:
    """Pair exact case outputs one-to-one between two known runs of one span.

    This normalizes repeated extraction output, not real occurrence identity.
    Each run's multiplicity survives, and different complete facts never pair.
    Callers must supply the original separate run batches from one prepared span.
    """
    return normalize_same_span_occurrence_runs(first, second, categories=frozenset({"case"}))


def normalize_same_span_occurrence_runs(
    first: list[CandidateMemory], second: list[CandidateMemory],
    *, categories: frozenset[str] = frozenset({"event", "case"}),
) -> list[CandidateMemory]:
    """Pair exact outputs from known native runs without losing multiplicity."""
    result = list(first)
    unmatched: dict[str, deque[int]] = defaultdict(deque)
    for index, candidate in enumerate(first):
        if candidate.category in categories and not candidate.target_uri and not candidate.write_operation_id:
            unmatched[case_draft_signature(candidate)].append(index)
    for candidate in second:
        if candidate.category in categories and not candidate.target_uri and not candidate.write_operation_id:
            matches = unmatched.get(case_draft_signature(candidate))
            if matches:
                index = matches.popleft()
                result[index] = merge_duplicate_event_sources(result[index], candidate)
                continue
        result.append(candidate)
    return result
