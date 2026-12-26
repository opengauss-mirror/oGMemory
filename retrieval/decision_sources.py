"""Request-local checks for passage inputs from authorized ReadAPI results."""
from copy import deepcopy
from dataclasses import dataclass

from core.dreaming_evidence import node_created_at
from core.models import RequestContext, RetrievedBlock
from core.operation_deadline import check_deadline
from extraction.agent_memory import memory_units
from retrieval.context_reader import agent_unit_revision, is_agent_memory_v1
from retrieval.error_policy import FATAL_READ_ERRORS
from retrieval.evidence_selector import has_evidence_field_value
from retrieval.identity import memory_identity
from retrieval.node_revision import canonical_revision

ReadKey = tuple[str, str | None]
_BASE_META_KEYS = ("when", "who", "unit_revision", "status", "lifecycle_status", "visibility")


def _base_fields(block: RetrievedBlock, meta: dict) -> dict:
    return {
        **{key: deepcopy(meta.get(key)) for key in _BASE_META_KEYS},
        "uri": block.uri,
        "category": block.category,
        "context_type": block.context_type,
        "abstract": block.abstract,
        "overview": block.overview,
        "created_at": node_created_at(meta),
        "canonical_revision": canonical_revision(block) if meta else None,
    }


@dataclass(frozen=True, repr=False)
class PassageSnapshot:
    identity: tuple[str, str]
    content: str | None
    metadata: dict


def passage_snapshot(block: RetrievedBlock | Exception | None) -> PassageSnapshot | None:
    """Capture an authorized read before merging any search metadata."""
    if isinstance(block, FATAL_READ_ERRORS):
        raise block
    if not isinstance(block, RetrievedBlock) or not has_evidence_field_value(block):
        return None
    if block.metadata is not None and not isinstance(block.metadata, dict):
        return None
    try:
        return _snapshot(block)
    except FATAL_READ_ERRORS:
        raise
    except Exception:
        return None


def _snapshot(block: RetrievedBlock) -> PassageSnapshot | None:
    meta = block.metadata or {}
    identity = memory_identity(block.uri, meta)
    if not identity[0]:
        return None
    fields = _base_fields(block, meta)
    is_agent_v1 = is_agent_memory_v1(meta)
    if block.category == "tool" or is_agent_v1:
        structured = meta.get("structured_fields")
        if not is_agent_v1 or not isinstance(structured, dict):
            return None
        if block.category == "tool":
            name = structured.get("tool_name")
            if not isinstance(name, str) or not name.strip():
                return None
            fields["tool_name"] = name
        units = memory_units(block.category, structured)
        if not isinstance(units, list) or not units:
            return None
        keys = {u["key"] for u in units if isinstance(u, dict)
                and isinstance(u.get("key"), str) and u["key"].strip()}
        if len(keys) != len(units) or (identity[1] and identity[1] not in keys):
            return None
        if not identity[1]:  # Whole nodes carry revisions per unit, not at the top level.
            fields["unit_revisions"] = {key: agent_unit_revision(meta, key) for key in keys}
    return PassageSnapshot(identity, block.content_excerpt, fields)


def invalid_passage_sources(snapshots: dict[ReadKey, PassageSnapshot], read_many, ctx: RequestContext) -> set[ReadKey]:
    """Return original keys for changed or inaccessible targets and background."""
    check_deadline()
    try:
        current = read_many(list(snapshots), ctx) if snapshots else {}
        invalid = set(snapshots) if not isinstance(current, dict) else {
            key for key, old in snapshots.items() if passage_snapshot(current.get(key)) != old or old is None
        }
    except FATAL_READ_ERRORS:
        raise
    except Exception:
        invalid = set(snapshots)
    check_deadline()
    return invalid
