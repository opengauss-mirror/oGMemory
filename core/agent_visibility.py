"""Agent read access within a tenant, shared by request and projection paths."""


def shared_agent_ids(cfg) -> frozenset[str]:
    if cfg.role_control_enabled and cfg.agent_shared_mode == "user":
        return frozenset(cfg.agent_shared_list)
    return frozenset()


def agent_readers(
    users: frozenset[str], agent_id: str, owner_user_id: str | None, shared: frozenset[str]
) -> frozenset[str]:
    """Restrict candidate users to the owner unless this Agent is shared."""
    if agent_id in shared:
        return users
    return frozenset({owner_user_id}) if owner_user_id and owner_user_id in users else frozenset()
