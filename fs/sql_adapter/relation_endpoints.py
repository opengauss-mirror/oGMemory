from core.errors import NodeNotFoundError
from fs.sql_adapter.dialect import SQLDialect, resolve_sql_dialect


def lock_relation_endpoints(
    cursor,
    account_id: str,
    uris: set[str],
    *,
    dialect: str | SQLDialect | None = None,
) -> int:
    """Lock existing endpoints in the same URI order as Dreaming merges."""
    if not uris:
        return 0
    adapter = resolve_sql_dialect(dialect)
    canonical_expr = adapter.json_extract_text("metadata", "dreaming_canonical_uri")
    in_sql, in_params = adapter.in_clause("uri", sorted(uris))
    cursor.execute(
        f"SELECT uri, status, {canonical_expr} "
        f"FROM context_nodes WHERE account_id=%s AND {in_sql} ORDER BY uri FOR UPDATE",
        (account_id, *in_params),
    )
    endpoints = cursor.fetchall()
    for uri, status, canonical_uri in endpoints:
        if status == "ARCHIVED" and canonical_uri:
            raise NodeNotFoundError(uri)
    return len(endpoints)
