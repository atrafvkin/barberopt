"""CLI entry point for importing synthetic data into the local demo."""

import argparse
import json

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from barberopt.auth.models import Role
from barberopt.config import Settings
from barberopt.db import create_database_engine
from barberopt.integrations.models import ExternalSource, ImportRun
from barberopt.integrations.sync import synchronize
from barberopt.integrations.synthetic import SyntheticSource
from barberopt.models import Account, Branch, Organization

DEMO_ORGANIZATION = "barberopt-demo"
DEMO_MASTER_EMAIL = "master@barberopt.test"
SOURCE_KEY = "synthetic-demo"


class DemoNotReady(ValueError):
    """The local demo does not have the explicit seed bindings."""


def import_demo(session: Session) -> tuple[ImportRun, ExternalSource]:
    organization = session.scalar(
        select(Organization).where(Organization.slug == DEMO_ORGANIZATION)
    )
    if organization is None:
        raise DemoNotReady()

    branches = dict(
        session.execute(
            select(Branch.code, Branch.id).where(
                Branch.organization_id == organization.id,
                Branch.code.in_(("demo-1", "demo-2")),
            )
        ).all()
    )
    master_id = session.scalar(
        select(Account.employee_id).where(
            Account.organization_id == organization.id,
            Account.email == DEMO_MASTER_EMAIL,
            Account.role == Role.MASTER.value,
        )
    )
    if set(branches) != {"demo-1", "demo-2"} or master_id is None:
        raise DemoNotReady()

    return synchronize(
        session,
        organization_id=organization.id,
        source_key=SOURCE_KEY,
        adapter=SyntheticSource(organization.timezone),
        bindings={
            ("branch", "branch-1"): branches["demo-1"],
            ("branch", "branch-2"): branches["demo-2"],
            ("employee", "employee-1"): master_id,
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="импорт синтетических смен и услуг")
    parser.add_argument("--organization", choices=(DEMO_ORGANIZATION,), required=True)
    parser.parse_args()
    try:
        settings = Settings()
    except ValidationError:
        parser.exit(2, "задайте настройки локального PostgreSQL.\n")

    database_url = settings.database_url.get_secret_value()
    url = make_url(database_url)
    if (
        settings.environment != "local"
        or url.host not in {"localhost", "127.0.0.1", "::1"}
        or {"host", "hostaddr", "service"}.intersection(url.query)
    ):
        parser.exit(
            2, "синтетический импорт доступен только на локальном PostgreSQL.\n"
        )

    engine = create_database_engine(database_url)
    try:
        with Session(engine) as session, session.begin():
            run, source = import_demo(session)
            result = {
                "run_id": str(run.id),
                "status": run.status,
                "error_code": run.error_code,
                "created": run.created,
                "linked": run.linked,
                "updated": run.updated,
                "unchanged": run.unchanged,
                "last_success_at": source.last_success_at.isoformat()
                if source.last_success_at
                else None,
            }
    except DemoNotReady:
        parser.exit(
            2, "сначала подготовьте демонстрационную организацию командой bootstrap.\n"
        )
    except SQLAlchemyError:
        parser.exit(
            2, "не удалось выполнить импорт. проверьте PostgreSQL и миграции.\n"
        )
    finally:
        engine.dispose()

    print(json.dumps(result, ensure_ascii=False))
    return 1 if result["status"] == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
