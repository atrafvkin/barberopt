from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import select

from barberopt.auth.models import Account, AuthSession, Role
from barberopt.auth.security import token_digest
from barberopt.db import DatabaseSession
from barberopt.errors import APIError, unauthorized

SESSION_COOKIE = "barberopt_session"
API_PREFIX = "/api/v1"


def current_account(request: Request, session: DatabaseSession) -> Account:
    digest = token_digest(request.cookies.get(SESSION_COOKIE))
    if digest is None:
        raise unauthorized()

    account = session.scalar(
        select(Account)
        .join(
            AuthSession,
            (Account.id == AuthSession.account_id)
            & (Account.organization_id == AuthSession.organization_id),
        )
        .where(
            AuthSession.token_hash == digest,
            AuthSession.expires_at > datetime.now(UTC),
            Account.disabled_at.is_(None),
        )
    )
    if account is None:
        raise unauthorized()
    return account


CurrentAccount = Annotated[Account, Depends(current_account)]


def owner_account(account: CurrentAccount) -> Account:
    if account.role != Role.OWNER:
        raise APIError(403, "forbidden", "недостаточно прав")
    return account


OwnerAccount = Annotated[Account, Depends(owner_account)]
