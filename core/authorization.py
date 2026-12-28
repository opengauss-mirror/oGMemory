"""Shared role checks for administrative account scope."""

from core.models import RequestContext, Role


def can_administer_account(actor: RequestContext, account_id: str) -> bool:
    role = Role(actor.role)
    return role == Role.ROOT or (role == Role.ADMIN and actor.account_id == account_id)
