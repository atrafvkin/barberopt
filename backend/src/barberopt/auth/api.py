from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from uuid import UUID

from fastapi import APIRouter, Request, Response
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from barberopt.auth.dependencies import (
    API_PREFIX,
    SESSION_COOKIE,
    CurrentAccount,
    OwnerAccount,
)
from barberopt.auth.models import (
    Account,
    AccountBranch,
    AccountEvent,
    AuthSession,
    Role,
)
from barberopt.auth.schemas import AccountCreate, AccountView, LoginInput
from barberopt.auth.security import (
    hash_token,
    password_hasher,
    token_digest,
    verify_password,
)
from barberopt.db import DatabaseSession
from barberopt.errors import APIError
from barberopt.organizations.models import Branch
from barberopt.staff.models import Employee

auth_router = APIRouter(prefix="/auth")
accounts_router = APIRouter(prefix="/accounts")


@auth_router.post("/login")
def login(
    credentials: LoginInput,
    request: Request,
    response: Response,
    session: DatabaseSession,
) -> AccountView:
    peer = request.client.host if request.client else "unknown"
    if not request.app.state.login_limiter.allow(peer):
        raise APIError(429, "too_many_attempts", "повторите попытку через минуту")

    account = session.scalar(
        select(Account).where(Account.email == credentials.email).with_for_update()
    )
    digest = (
        account.password_hash
        if account is not None
        else request.app.state.dummy_password_hash
    )
    verified = verify_password(digest, credentials.password.get_secret_value())
    if not verified or account is None or account.disabled_at is not None:
        raise APIError(401, "invalid_credentials", "неверный адрес или пароль")

    now = datetime.now(UTC)
    age = timedelta(hours=request.app.state.settings.session_hours)
    previous = token_digest(request.cookies.get(SESSION_COOKIE))
    if previous is not None:
        session.execute(delete(AuthSession).where(AuthSession.token_hash == previous))
    session.execute(
        delete(AuthSession).where(
            AuthSession.organization_id == account.organization_id,
            AuthSession.account_id == account.id,
            AuthSession.expires_at <= now,
        )
    )
    token = token_urlsafe(32)
    session.add(
        AuthSession(
            token_hash=hash_token(token),
            organization_id=account.organization_id,
            account_id=account.id,
            expires_at=now + age,
        )
    )
    session.commit()
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=int(age.total_seconds()),
        path=API_PREFIX,
        secure=request.app.state.settings.secure_cookie,
        httponly=True,
        samesite="strict",
    )
    return AccountView.model_validate(account)


@auth_router.get("/me")
def me(account: CurrentAccount) -> AccountView:
    return AccountView.model_validate(account)


@auth_router.post("/logout", status_code=204)
def logout(request: Request, response: Response, session: DatabaseSession) -> None:
    digest = token_digest(request.cookies.get(SESSION_COOKIE))
    if digest is not None:
        session.execute(delete(AuthSession).where(AuthSession.token_hash == digest))
        session.commit()
    response.delete_cookie(
        key=SESSION_COOKIE,
        path=API_PREFIX,
        secure=request.app.state.settings.secure_cookie,
        httponly=True,
        samesite="strict",
    )


@accounts_router.post("", status_code=201)
def create_account(
    payload: AccountCreate, owner: OwnerAccount, session: DatabaseSession
) -> AccountView:
    organization_id = owner.organization_id
    if payload.employee_id is not None:
        employee_id = session.scalar(
            select(Employee.id).where(
                Employee.organization_id == organization_id,
                Employee.id == payload.employee_id,
            )
        )
        if employee_id is None:
            raise APIError(422, "invalid_employee", "сотрудник недоступен")

    branch_ids = set(payload.branch_ids)
    if branch_ids:
        available = set(
            session.scalars(
                select(Branch.id).where(
                    Branch.organization_id == organization_id, Branch.id.in_(branch_ids)
                )
            )
        )
        if available != branch_ids:
            raise APIError(422, "invalid_branches", "один из филиалов недоступен")

    account = Account(
        email=payload.email,
        password_hash=password_hasher.hash(payload.password.get_secret_value()),
        organization_id=organization_id,
        employee_id=payload.employee_id,
        role=payload.role,
    )
    try:
        session.add(account)
        session.flush()
        session.add_all(
            AccountBranch(
                organization_id=organization_id, account_id=account.id, branch_id=branch
            )
            for branch in branch_ids
        )
        session.add(
            AccountEvent(
                organization_id=organization_id,
                actor_id=owner.id,
                target_id=account.id,
                action="created",
            )
        )
        session.commit()
    except IntegrityError:
        session.rollback()
        raise APIError(
            409, "account_conflict", "учётная запись уже существует"
        ) from None
    return AccountView.model_validate(account)


@accounts_router.post("/{account_id}/disable", status_code=204)
def disable_account(
    account_id: UUID, owner: OwnerAccount, session: DatabaseSession
) -> None:
    account = session.scalar(
        select(Account)
        .where(
            Account.organization_id == owner.organization_id, Account.id == account_id
        )
        .with_for_update()
    )
    if account is None:
        raise APIError(404, "account_not_found", "учётная запись недоступна")
    if account.role == Role.OWNER:
        raise APIError(
            403, "forbidden", "учётную запись владельца нельзя отключить здесь"
        )
    if account.disabled_at is not None:
        return

    account.disabled_at = datetime.now(UTC)
    session.execute(
        delete(AuthSession).where(
            AuthSession.organization_id == owner.organization_id,
            AuthSession.account_id == account.id,
        )
    )
    session.add(
        AccountEvent(
            organization_id=owner.organization_id,
            actor_id=owner.id,
            target_id=account.id,
            action="disabled",
        )
    )
    session.commit()
