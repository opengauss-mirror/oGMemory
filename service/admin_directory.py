"""Administrative account directory access, preserving caller-owned scope."""

from core.authorization import can_administer_account
from core.models import RequestContext


def require_admin_account(actor: RequestContext, account_id: str, *, error_type=PermissionError) -> None:
    if not can_administer_account(actor, account_id):
        raise error_type("account access denied")


def list_account_users(admin, actor: RequestContext, account_id: str):
    return admin.list_users(actor, account_id).get("users", [])


def list_account_agents(admin, actor: RequestContext, account_id: str):
    return admin.list_agents(actor, account_id).get("agents", [])


def registered_user_ids(users) -> set[str]:
    return {str(user["user_id"]) for user in users if user.get("user_id")}


def registered_agent_owners(user_ids: set[str], agents):
    """Yield only Agents bound to a known user in this directory snapshot."""
    for agent in agents:
        user_id = str(agent.get("owner_user_id") or "")
        agent_id = str(agent.get("agent_id") or "")
        if user_id in user_ids and agent_id:
            yield user_id, agent_id
