"""Shared metadata for decision model inputs."""

def decision_metadata(metadata: dict) -> dict[str, str]:
    result = {}
    for field in ("when", "who"):
        value = metadata.get(field)
        value = [value] if isinstance(value, str) else value
        if not isinstance(value, (list, tuple, set)):
            continue
        parts = (part for part in value if isinstance(part, str))
        ordered = sorted(parts) if isinstance(value, set) else parts
        cleaned = (" ".join(part.split()) for part in ordered)
        if text := ", ".join(filter(None, cleaned)):
            text.encode("utf-8")
            result[field] = text[:256]
    return result
