from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from barberopt.auth.dependencies import CurrentAccount
from barberopt.auth.policy import accessible_branch_ids
from barberopt.db import DatabaseSession
from barberopt.organizations.models import Branch, Organization

router = APIRouter()


class OrganizationView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    timezone: str


class BranchView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    code: str
    name: str


@router.get("/organization")
def organization(account: CurrentAccount, session: DatabaseSession) -> OrganizationView:
    item = session.scalars(
        select(Organization).where(Organization.id == account.organization_id)
    ).one()
    return OrganizationView.model_validate(item)


@router.get("/branches")
def branches(account: CurrentAccount, session: DatabaseSession) -> list[BranchView]:
    items = session.scalars(
        select(Branch)
        .where(
            Branch.organization_id == account.organization_id,
            Branch.id.in_(accessible_branch_ids(account)),
        )
        .order_by(Branch.code)
    )
    return [BranchView.model_validate(item) for item in items]
