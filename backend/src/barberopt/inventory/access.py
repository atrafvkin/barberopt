"""Use the existing branch memberships and explicit per-branch inventory grants."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, Role
from barberopt.auth.policy import accessible_branch_ids as branch_scope
from barberopt.errors import APIError, unauthorized
from barberopt.inventory.models import (
    ADMIN_CAPABILITIES,
    OPERATION_KINDS,
    InventoryAdminGrant,
)
from barberopt.organizations.models import Branch, Organization

_MASTER_ACTIONS = {"issue", "replace", "finish", "sale"}


def lock_inventory(session: Session, organization_id: UUID) -> None:
    """Serialize inventory writes before reading config, grants or balances."""
    identifier = session.scalar(
        select(Organization.id)
        .where(Organization.id == organization_id)
        .with_for_update(key_share=True)
    )
    if identifier is None:
        raise APIError(404, "organization_unavailable", "организация недоступна")


def _require_active(account: Account) -> None:
    if account.disabled_at is not None:
        raise unauthorized()


def accessible_branch_ids(session: Session, account: Account) -> frozenset[UUID]:
    _require_active(account)
    return frozenset(session.scalars(branch_scope(account)))


def require_catalog(
    session: Session, account: Account, *, action: str = "read"
) -> None:
    _require_active(account)
    if account.role == Role.OWNER:
        return
    has_branch = session.scalar(branch_scope(account).limit(1)) is not None
    if has_branch and (
        action == "read" or (action == "create_product" and account.role == Role.ADMIN)
    ):
        return
    raise APIError(403, "inventory_forbidden", "недостаточно складских полномочий")


def require_branch(
    session: Session, account: Account, branch_id: UUID, *, action: str = "read"
) -> Branch:
    _require_active(account)
    branch = session.scalar(
        select(Branch).where(
            Branch.organization_id == account.organization_id,
            Branch.id == branch_id,
            Branch.id.in_(branch_scope(account)),
        )
    )
    if branch is None:
        raise APIError(403, "branch_unavailable", "филиал недоступен")
    if action == "read" or (
        account.role == Role.OWNER and action in (*OPERATION_KINDS, "configure")
    ):
        return branch
    if account.role == Role.MASTER and action in _MASTER_ACTIONS:
        return branch
    if (
        account.role == Role.ADMIN
        and action in ADMIN_CAPABILITIES
        and session.get(
            InventoryAdminGrant,
            (account.organization_id, branch_id, account.id, action),
            populate_existing=True,
        )
        is not None
    ):
        return branch
    raise APIError(403, "inventory_forbidden", "недостаточно складских полномочий")
