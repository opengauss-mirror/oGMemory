"""Storage contract for shared items whose body has been logically purged."""

PURGED_STATE = "PURGED"
PURGED_NODE_STATUS = "ARCHIVED"
PURGED_BODY = ""


def is_purged_shared_node(row):
    """Recognize both pending-reclaim and reclaimed shared tombstones."""
    return (
        row["owner_space"].startswith("space:")
        and row["status"] == PURGED_NODE_STATUS
        and row["metadata"].get("state") == PURGED_STATE
        and "agfs_content" not in row["metadata"]
        and all(row[field] == PURGED_BODY for field in ("content", "abstract", "overview"))
    )
