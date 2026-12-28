"""Exclusive lower bounds for SQL list and scan queries."""


def cursor_clause(column: str, cursor: str | None, *, named: bool = False):
    """Return an optional SQL fragment and its positional or named bindings."""
    if column not in {
        "uri", "account_id", "user_id", "agent_id", "s.space_id", "r.rule_id", "job_id",
        "log_id", "i.item_id", "p.agent_id", "p.user_id", "n.uri",
    }:
        raise ValueError("Unsupported SQL cursor column")
    if not cursor:
        return "", {} if named else ()
    if named:
        key = "after_" + column.split(".")[-1]
        return f" AND {column} > %({key})s", {key: cursor}
    return f" AND {column} > %s", (cursor,)
