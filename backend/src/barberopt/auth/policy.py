from uuid import UUID

from sqlalchemy import Select, select

from barberopt.auth.models import Account, AccountBranch, Role
from barberopt.organizations.models import Branch
from barberopt.staff.models import EmployeeBranch


def accessible_branch_ids(account: Account) -> Select[tuple[UUID]]:
    if account.role == Role.OWNER:
        return select(Branch.id).where(
            Branch.organization_id == account.organization_id
        )
    if account.role == Role.ADMIN:
        return select(AccountBranch.branch_id).where(
            AccountBranch.organization_id == account.organization_id,
            AccountBranch.account_id == account.id,
        )
    return select(EmployeeBranch.branch_id).where(
        EmployeeBranch.organization_id == account.organization_id,
        EmployeeBranch.employee_id == account.employee_id,
    )
