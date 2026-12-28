"""Shared canonical node revision parsing for retrieval."""


def canonical_revision(block):
    """Return a concrete canonical revision; missing/unversioned data fails closed."""
    metadata = getattr(block, "metadata", None) or {}
    value = metadata.get("version", metadata.get("canonical_revision"))
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        revision = int(value)
    except (TypeError, ValueError):
        return None
    return revision if revision > 0 else None
