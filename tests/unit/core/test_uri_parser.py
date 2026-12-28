"""Account-relative write operation paths used by migration."""

import pytest

from core.uri_parser import write_operation_path


@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        (["users", "alice", "memories", ".write_operations"], True),
        (["users", "alice", "memories", ".write_operations", "receipt.json"], True),
        (("agents", "bot", "memories", ".write_operations", "receipt.json"), True),
        (["users", "alice", "memories"], False),
        (("users", "alice", "profile", ".write_operations"), False),
        (["resources", "docs", "memories", ".write_operations"], False),
        (("agents", "bot", "memories", "notes", "memories", ".write_operations"), False),
    ],
)
def test_write_operation_path(parts, expected):
    assert write_operation_path(parts) is expected
