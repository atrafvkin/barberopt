import argparse
import sys
from getpass import getpass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, AccountBranch, Role
from barberopt.auth.security import password_hasher, validate_new_password
from barberopt.config import Settings
from barberopt.db import create_database_engine
from barberopt.organizations.models import Branch, Organization
from barberopt.staff.models import Employee, EmployeeBranch

DEMO_SLUG = "barberopt-demo"
DEMO_ACCOUNTS = {
    Role.OWNER: "owner@barberopt.test",
    Role.ADMIN: "admin@barberopt.test",
    Role.MASTER: "master@barberopt.test",
}


def bootstrap_demo(session: Session, password: str) -> Organization:
    validate_new_password(password)
    statement = insert(Organization).values(
        slug=DEMO_SLUG, name="Демонстрационная организация", timezone="Europe/Moscow"
    )
    organization = session.scalars(
        statement.on_conflict_do_nothing(index_elements=[Organization.slug]).returning(
            Organization
        )
    ).one_or_none()
    if organization is None:
        return session.scalars(
            select(Organization).where(Organization.slug == DEMO_SLUG)
        ).one()

    branches = [
        Branch(organization_id=organization.id, code="demo-1", name="Демо филиал 1"),
        Branch(organization_id=organization.id, code="demo-2", name="Демо филиал 2"),
    ]
    employee = Employee(organization_id=organization.id, name="Демо Мастер")
    session.add_all([*branches, employee])
    session.flush()
    session.add_all(
        EmployeeBranch(
            organization_id=organization.id,
            employee_id=employee.id,
            branch_id=branch.id,
        )
        for branch in branches
    )

    accounts = {
        role: Account(
            organization_id=organization.id,
            email=email,
            role=role,
            employee_id=employee.id if role == Role.MASTER else None,
            password_hash=password_hasher.hash(password),
        )
        for role, email in DEMO_ACCOUNTS.items()
    }
    session.add_all(accounts.values())
    session.flush()
    session.add(
        AccountBranch(
            organization_id=organization.id,
            account_id=accounts[Role.ADMIN].id,
            branch_id=branches[0].id,
        )
    )
    return organization


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Подготовить локальную демо-организацию"
    )
    parser.add_argument("--password-stdin", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    url = settings.database_url.get_secret_value()
    target = make_url(url)
    if (
        settings.environment != "local"
        or target.host
        not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }
        or {"host", "hostaddr", "service"}.intersection(target.query)
    ):
        parser.exit(2, "демо-подготовка доступна только на локальном PostgreSQL\n")
    if args.password_stdin:
        password = sys.stdin.readline(258).rstrip("\r\n")
    else:
        if not sys.stdin.isatty():
            parser.exit(2, "используйте терминал или --password-stdin\n")
        password = getpass("пароль для демонстрационных аккаунтов: ")
    try:
        validate_new_password(password)
    except ValueError:
        parser.exit(2, "длина пароля должна быть от 12 до 256 символов\n")

    engine = create_database_engine(url)
    try:
        with Session(engine) as session, session.begin():
            bootstrap_demo(session, password)
    finally:
        engine.dispose()
    print(
        "демо-организация готова. существующие пароли при повторном запуске сохранены."
    )


if __name__ == "__main__":
    main()
