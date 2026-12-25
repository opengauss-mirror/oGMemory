"""First and subsequent pages use the same cursor contract across shared spaces."""

import pytest

from fs.sql_adapter.pagination import cursor_clause as _cursor_clause


@pytest.mark.parametrize("column", ["uri", "account_id", "agent_id", "user_id", "s.space_id", "r.rule_id", "job_id", "log_id", "i.item_id", "n.uri"])
def test_cursor_clause_binds_only_a_nonempty_lower_bound(column):
    assert _cursor_clause(column, None) == ("", ())
    assert _cursor_clause(column, "") == ("", ())
    value = "second ' page"
    assert _cursor_clause(column, value) == (f" AND {column} > %s", (value,))


def test_cursor_clause_requires_a_known_column():
    with pytest.raises(ValueError, match="cursor column"):
        _cursor_clause("other_column", "last")


@pytest.mark.parametrize("column", ["p.user_id", "p.agent_id", "i.item_id"])
def test_named_cursor_clause_omits_first_page_and_binds_one_value(column):
    assert _cursor_clause(column, "", named=True) == ("", {})
    assert _cursor_clause(column, None, named=True) == ("", {})
    key = "after_" + column.split(".")[-1]
    assert _cursor_clause(column, "last", named=True) == (f" AND {column} > %({key})s", {key: "last"})


@pytest.mark.parametrize("column", ["account_id", "user_id", "agent_id"])
def test_control_plane_cursor_precedes_search_binding(column):
    from server.sql_control_plane_store import SQLControlPlaneStore

    first, first_values = SQLControlPlaneStore._page_filters(column, "", "query")
    next_page, values = SQLControlPlaneStore._page_filters(column, "last", "query")
    assert first_values == ["query"] and first.count("%s") == 1
    assert values == ["last", "query"] and next_page.count("%s") == 2
    assert next_page.index(f"{column} > %s") < next_page.index("POSITION")
