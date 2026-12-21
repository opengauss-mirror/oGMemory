from datetime import UTC, datetime

from commit.archive_builder import ArchiveBuilder
from commit.deterministic import plan_deterministic_write
from core.evidence import deterministic_payload
from core.models import CandidateMemory, RequestContext
from providers.llm.mock_llm import MockLLM


def test_deterministic_merge_preserves_creation_times():
    ctx = RequestContext("acct", "user", "agent", "session", "trace")
    uri = "ctx://acct/users/user/memories/preferences/det_drinks"
    candidate = CandidateMemory("preference", "user", "det_drinks", "Drinks", "Tea", "Tea", 1.0)
    builder = ArchiveBuilder(MockLLM())
    first = deterministic_payload([{"fact_id": "1", "quote": "I like tea.", "source_refs": []}])
    before = datetime.now(UTC)
    current = builder.build(candidate, plan_deterministic_write(candidate, uri, first, None), ctx)
    assert before <= datetime.fromisoformat(current.metadata["created_at"]) <= datetime.now(UTC)
    current.metadata.update(
        created_at="2025-01-01T00:00:00Z", _storage_created_at="2025-02-01T00:00:00Z",
    )

    second = deterministic_payload([{"fact_id": "2", "quote": "I like coffee.", "source_refs": []}])
    plan = plan_deterministic_write(candidate, uri, second, current)
    assert plan.action == "merge"
    assert plan.merged_fields["created_at"] == current.metadata["created_at"]
    assert plan.merged_fields["_storage_created_at"] == current.metadata["_storage_created_at"]
    assert plan.merged_fields["identity_metadata"].keys() == {"deterministic"}
    node = builder.build(candidate, plan, ctx)
    assert node.metadata["created_at"] == "2025-01-01T00:00:00Z"
    assert node.metadata["_storage_created_at"] == "2025-02-01T00:00:00Z"
