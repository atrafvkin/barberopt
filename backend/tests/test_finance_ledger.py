from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from random import Random
from secrets import token_urlsafe
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError
from test_workday_inventory import report_payload

from barberopt.auth.models import Account, Role
from barberopt.bootstrap import DEMO_ACCOUNTS, bootstrap_demo
from barberopt.config import Settings
from barberopt.finance.balances import fold_balance
from barberopt.finance.ledger import account_balance, pending_violation_reversals
from barberopt.finance.models import FinanceOperation
from barberopt.main import create_app
from barberopt.organizations.models import Branch, Organization
from barberopt.scheduling import workday as attendance
from barberopt.scheduling.models import WorkShift
from barberopt.staff.models import Employee

API = "/api/v1/finance"
HEADERS = {"X-Barberopt-Request": "1"}


@dataclass(frozen=True)
class Scenario:
    organization_id: UUID
    employee_id: UUID
    branch_id: UUID
    another_employee_id: UUID
    foreign_employee_id: UUID
    password: str = field(repr=False)

    @property
    def master(self) -> str:
        return f"{API}/masters/{self.employee_id}"


@pytest.fixture
def scenario(session_factory) -> Scenario:
    password = token_urlsafe(27)
    with session_factory.begin() as session:
        org = bootstrap_demo(session, password)
        employee = session.scalar(
            select(Account.employee_id).where(
                Account.organization_id == org.id, Account.role == Role.MASTER
            )
        )
        first = session.scalar(
            select(Branch.id)
            .where(Branch.organization_id == org.id)
            .order_by(Branch.code)
        )
        foreign = Organization(
            slug="finance-test-other", name="Другая учебная организация"
        )
        session.add(foreign)
        session.flush()
        another = Employee(organization_id=org.id, name="Другой учебный мастер")
        outside = Employee(organization_id=foreign.id, name="Внешний учебный мастер")
        session.add_all((another, outside))
        session.flush()
        return Scenario(org.id, employee, first, another.id, outside.id, password)


@pytest.fixture
def app(postgres_url):
    return create_app(Settings(database_url=postgres_url, environment="local"))


@pytest.fixture
def client(app, scenario):
    with TestClient(app, headers=HEADERS) as application:
        login(application, scenario)
        yield application


def login(client, scenario, role=Role.OWNER):
    client.cookies.clear()
    result = client.post(
        "/api/v1/auth/login",
        json={"email": DEMO_ACCOUNTS[role], "password": scenario.password},
    )
    assert result.status_code == 200


def opening(client, scenario, amount: int, **extra):
    return client.post(
        f"{scenario.master}/opening",
        json={
            "key": "opening",
            "reason": "Подтверждённое учебное состояние",
            "balance_kopecks": amount,
            **extra,
        },
    )


def adjustment(client, scenario, amount: int, key: str, **extra):
    return client.post(
        f"{scenario.master}/adjustments",
        json={
            "key": key,
            "reason": "Учебная финансовая сверка",
            "amount_kopecks": amount,
            **extra,
        },
    )


def quote_and_post(client, scenario, amount: int, key: str, *, resource="payouts"):
    link = f"{scenario.master}/{resource}"
    request = {"amount_kopecks": amount}
    quote = client.post(f"{link}/preview", json=request)
    assert quote.status_code == 200, quote.json()
    data = quote.json()
    if data["payout_advance_kopecks"]:
        request["confirmed_advance_kopecks"] = data["payout_advance_kopecks"]
    response = client.post(
        link, json={**request, "key": key, "preview_token": data["preview_token"]}
    )
    assert response.status_code == 200, response.json()
    return response.json()


def reverse(client, operation_id, key="reverse"):
    return client.post(
        f"{API}/operations/{operation_id}/reverse",
        json={"key": key, "reason": "Ошибка документа подтверждена"},
    )


def state(session_factory, scenario):
    with session_factory() as session:
        result = account_balance(
            session,
            organization_id=scenario.organization_id,
            employee_id=scenario.employee_id,
        )
        assert result.balance_kopecks == (
            result.due_kopecks
            - result.advance_kopecks
            - result.overpayment_kopecks
            - result.unreconciled_debit_kopecks
        )
        return result


def ended_workday(client, scenario):
    login(client, scenario, Role.MASTER)
    arrival = client.post(
        "/api/v1/workdays/check-in",
        json={"branch_id": str(scenario.branch_id), "request_id": str(uuid4())},
    )
    assert arrival.status_code == 200
    day = f"/api/v1/workdays/{arrival.json()['id']}"
    assert client.post(f"{day}/finish").status_code == 200
    return day


def report_tips(client, day, amount, *, previous=None):
    edit = {"base_version": previous, "tips_kopecks": amount, "services_complete": True}
    preview = client.post(f"{day}/report/preview", json=edit)
    assert preview.status_code == 200, preview.json()
    result = client.post(
        f"{day}/report/confirm",
        json=report_payload(
            edit,
            preview.json(),
            str(uuid4()),
            reason="Подтверждена сумма чаевых" if previous is not None else None,
        ),
    )
    assert result.status_code == 200, result.json()
    assert result.json()["snapshot"]["totals"]["earnings_kopecks"] == amount


def test_rebuilt_report_clears_its_payout_excess_and_keeps_other_claims(
    client, scenario, session_factory
):
    day = ended_workday(client, scenario)
    report_tips(client, day, 100_000)
    login(client, scenario)
    payout = quote_and_post(client, scenario, 100_000, "paid-report")
    report_tips(client, day, 60_000, previous=1)
    assert state(session_factory, scenario).overpayment_kopecks == 40_000
    report_tips(client, day, 100_000, previous=2)
    restored = state(session_factory, scenario)
    assert restored.due_kopecks == restored.overpayment_kopecks == 0

    report_tips(client, day, 60_000, previous=3)
    report_tips(client, day, 50_000, previous=4)
    with session_factory() as session:
        deltas = session.scalars(
            select(FinanceOperation)
            .where(
                FinanceOperation.kind == "accrual_delta",
                FinanceOperation.report_version.in_((4, 5)),
            )
            .order_by(FinanceOperation.report_version)
        ).all()

    other_day = ended_workday(client, scenario)
    report_tips(client, other_day, 20_000)
    after_other = state(session_factory, scenario)
    assert (after_other.due_kopecks, after_other.overpayment_kopecks) == (
        20_000,
        50_000,
    )
    login(client, scenario)
    unrelated = adjustment(client, scenario, -30_000, "unrelated-report-debit").json()
    quote_and_post(client, scenario, 10_000, "retained-advance", resource="advances")
    report_tips(client, day, 75_000, previous=5)
    partial = state(session_factory, scenario)
    assert partial.advance_kopecks == 10_000 and partial.due_kopecks == 0
    assert {
        str(item.operation_id): item.amount_kopecks for item in partial.overpayments
    } == {
        str(deltas[0].id): 25_000,
        unrelated["id"]: 10_000,
    }

    report_tips(client, day, 100_000, previous=6)
    remaining = state(session_factory, scenario)
    assert remaining.advance_kopecks == 10_000
    assert {
        str(item.operation_id): item.amount_kopecks for item in remaining.overpayments
    } == {unrelated["id"]: 10_000}
    report_tips(client, day, 115_000, previous=7)
    extra = state(session_factory, scenario)
    assert (extra.due_kopecks, extra.advance_kopecks, extra.overpayment_kopecks) == (
        5000,
        0,
        10_000,
    )
    assert reverse(client, payout["id"], "undo-report-payout").status_code == 200
    final = state(session_factory, scenario)
    assert (final.due_kopecks, final.overpayment_kopecks) == (95_000, 0)


def test_rebuilt_report_clears_its_uncovered_debit(client, scenario, session_factory):
    day = ended_workday(client, scenario)
    report_tips(client, day, 5000)
    login(client, scenario)
    assert adjustment(client, scenario, -5000, "offset").status_code == 200
    report_tips(client, day, 3000, previous=1)
    assert state(session_factory, scenario).unreconciled_debit_kopecks == 2000
    report_tips(client, day, 3800, previous=2)
    partial = state(session_factory, scenario)
    assert partial.due_kopecks == partial.overpayment_kopecks == 0
    assert partial.unreconciled_debit_kopecks == 1200
    report_tips(client, day, 5000, previous=3)
    final = state(session_factory, scenario)
    assert final.unreconciled_debit_kopecks == final.due_kopecks == 0


def test_effective_date_preview_and_retry_after_later_credit(
    client, scenario, session_factory
):
    old_date = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    newer_date = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    first = opening(client, scenario, 188_000, effective_at=newer_date)
    assert first.status_code == 200
    assert (
        opening(client, scenario, 188_000, effective_at=newer_date).json()
        == first.json()
    )
    assert opening(client, scenario, 500, key="another-opening").status_code == 409
    assert datetime.fromisoformat(
        first.json()["effective_at"]
    ) == datetime.fromisoformat(newer_date)
    assert datetime.fromisoformat(first.json()["recorded_at"]) > datetime.fromisoformat(
        newer_date
    )

    preview_link = f"{scenario.master}/payouts/preview"
    post_link = f"{scenario.master}/payouts"
    assert client.post(preview_link, json={"amount_kopecks": True}).status_code == 422
    assert client.post(preview_link, json={"amount_kopecks": 1.5}).status_code == 422
    draft = {"amount_kopecks": 100_000}
    quote = client.post(preview_link, json=draft).json()
    assert state(session_factory, scenario).revision == 1
    post = {**draft, "key": "partial", "preview_token": quote["preview_token"]}
    assert (
        client.post(post_link, json={**post, "effective_at": old_date}).status_code
        == 409
    )
    assert (
        client.post(post_link, json={**post, "amount_kopecks": 100_001}).status_code
        == 409
    )
    assert client.post(f"{scenario.master}/advances", json=post).status_code == 409
    assert (
        client.post(
            f"{API}/masters/{scenario.another_employee_id}/payouts", json=post
        ).status_code
        == 409
    )
    paid = client.post(post_link, json=post)
    assert paid.status_code == 200, paid.json()
    assert paid.json()["payout_settlement_kopecks"] == 100_000
    assert paid.json()["payout_advance_kopecks"] == 0
    assert state(session_factory, scenario).due_kopecks == 88_000

    assert (
        adjustment(
            client, scenario, 15_000, "later-credit", effective_at=old_date
        ).status_code
        == 200
    )
    assert state(session_factory, scenario).due_kopecks == 103_000
    retry = client.post(post_link, json={**post, "preview_token": "0" * 64})
    assert retry.json() == paid.json()
    conflict = client.post(post_link, json={**post, "amount_kopecks": 100_001})
    assert (
        conflict.status_code == 409
        and conflict.json()["error"]["code"] == "finance_request_conflict"
    )

    dated_quote = client.post(
        preview_link, json={**draft, "effective_at": old_date}
    ).json()
    assert (
        client.post(
            post_link,
            json={
                **post,
                "key": "dated",
                "effective_at": newer_date,
                "preview_token": dated_quote["preview_token"],
            },
        ).json()["error"]["code"]
        == "finance_preview_stale"
    )
    assert state(session_factory, scenario).revision == 3


def test_advance_split_fifo_and_reversal_after_more_credits(
    client, scenario, session_factory
):
    assert opening(client, scenario, 400_000).status_code == 200
    path = f"{scenario.master}/payouts"
    data = {"amount_kopecks": 600_000}
    preview = client.post(f"{path}/preview", json=data).json()
    assert (
        preview["payout_settlement_kopecks"],
        preview["payout_advance_kopecks"],
    ) == (400_000, 200_000)
    assert preview["projected_balance"]["advance_kopecks"] == 200_000
    payload = {**data, "key": "with-advance", "preview_token": preview["preview_token"]}
    rejected = client.post(path, json=payload)
    assert (
        rejected.status_code == 409
        and rejected.json()["error"]["code"] == "finance_advance_confirmation_required"
    )
    assert (
        client.post(
            path, json={**payload, "confirmed_advance_kopecks": 199_999}
        ).status_code
        == 409
    )
    first = client.post(
        path, json={**payload, "confirmed_advance_kopecks": 200_000}
    ).json()
    assert (
        first["payout_total_kopecks"] == 600_000 and first["amount_kopecks"] == -600_000
    )
    second = quote_and_post(
        client, scenario, 100_000, "second-advance", resource="advances"
    )
    assert state(session_factory, scenario).advance_kopecks == 300_000

    assert adjustment(client, scenario, 250_000, "next-credit").status_code == 200
    after_credit = state(session_factory, scenario)
    assert after_credit.advance_kopecks == 50_000 and after_credit.due_kopecks == 0
    restored = reverse(client, first["id"], "undo-first")
    assert restored.status_code == 200, restored.json()
    assert (
        restored.json()["amount_kopecks"] == 600_000
        and restored.json()["related_operation_id"] == first["id"]
    )
    assert reverse(client, first["id"], "undo-first").json() == restored.json()
    assert reverse(client, first["id"], "undo-first-again").status_code == 409
    assert (
        reverse(client, restored.json()["id"], "undo-the-reversal").status_code == 409
    )
    settled = state(session_factory, scenario)
    assert (
        settled.due_kopecks,
        settled.advance_kopecks,
        settled.overpayment_kopecks,
    ) == (550_000, 0, 0)
    assert reverse(client, second["id"], "undo-second").status_code == 200
    assert state(session_factory, scenario).due_kopecks == 650_000


def test_negative_adjustment_and_cash_evidence_remain_distinct(
    client, scenario, session_factory
):
    assert opening(client, scenario, 1000).status_code == 200
    quote_and_post(client, scenario, 1000, "paid")
    excess = adjustment(client, scenario, -1600, "negative")
    assert excess.status_code == 200, excess.json()
    negative_id = excess.json()["id"]
    negative = state(session_factory, scenario)
    assert (
        negative.due_kopecks,
        negative.overpayment_kopecks,
        negative.unreconciled_debit_kopecks,
    ) == (0, 1000, 600)
    assert str(negative.overpayments[0].operation_id) == negative_id
    assert negative.overpayments[0].reason == excess.json()["reason"]
    quote_and_post(client, scenario, 300, "separate-advance", resource="advances")
    combined = state(session_factory, scenario)
    assert (combined.advance_kopecks, combined.overpayment_kopecks) == (300, 1000)
    assert adjustment(client, scenario, 500, "subsequent-credit").status_code == 200
    credit = state(session_factory, scenario)
    assert (credit.due_kopecks, credit.advance_kopecks, credit.overpayment_kopecks) == (
        200,
        0,
        1000,
    )
    assert reverse(client, negative_id, "remove-source").status_code == 200
    restored = state(session_factory, scenario)
    assert (
        restored.due_kopecks,
        restored.overpayment_kopecks,
        restored.unreconciled_debit_kopecks,
    ) == (200, 0, 0)


def test_reversal_removes_only_overpayment_supported_by_that_document(
    client, scenario, session_factory
):
    assert opening(client, scenario, 1000).status_code == 200
    first = quote_and_post(client, scenario, 600, "first-payment")
    quote_and_post(client, scenario, 400, "second-payment")
    assert adjustment(client, scenario, -800, "negative").status_code == 200
    assert state(session_factory, scenario).overpayment_kopecks == 800
    assert reverse(client, first["id"]).status_code == 200
    remaining = state(session_factory, scenario)
    assert remaining.overpayment_kopecks == 200 and remaining.due_kopecks == 0


def test_unpaid_negative_adjustment_does_not_consume_future_credit(
    client, scenario, session_factory
):
    debit = adjustment(client, scenario, -2500, "documented-debit")
    assert debit.status_code == 200
    before_credit = state(session_factory, scenario)
    assert before_credit.overpayment_kopecks == 0
    assert before_credit.unreconciled_debit_kopecks == 2500
    assert adjustment(client, scenario, 1500, "earned").status_code == 200
    after_credit = state(session_factory, scenario)
    assert after_credit.due_kopecks == 1500
    assert after_credit.unreconciled_debit_kopecks == 2500
    assert reverse(client, debit.json()["id"]).status_code == 200
    assert state(session_factory, scenario).due_kopecks == 1500


def test_opening_advance_reversal_after_earnings(client, scenario, session_factory):
    source = opening(client, scenario, -2500).json()
    assert source["payout_total_kopecks"] is None
    assert state(session_factory, scenario).advance_kopecks == 2500
    assert adjustment(client, scenario, 1200, "verified-credit").status_code == 200
    assert state(session_factory, scenario).advance_kopecks == 1300
    assert reverse(client, source["id"], "reverse-opening").status_code == 200
    result = state(session_factory, scenario)
    assert (
        result.due_kopecks == 1200
        and result.advance_kopecks == result.overpayment_kopecks == 0
    )
    assert opening(client, scenario, 500, key="reopen").status_code == 409


@pytest.mark.parametrize("advance_first", [False, True])
def test_linked_reversals_restore_the_remaining_deliberate_advance(
    client, scenario, session_factory, advance_first
):
    if not advance_first:
        credit = adjustment(client, scenario, 100_000, "credit").json()
    first = quote_and_post(client, scenario, 100_000, "first")
    assert first["payout_advance_kopecks"] == (100_000 if advance_first else 0)
    if advance_first:
        credit = adjustment(client, scenario, 100_000, "credit").json()
    second = quote_and_post(client, scenario, 100_000, "remaining", resource="advances")
    assert second["payout_advance_kopecks"] == 100_000
    reversed_payout = reverse(client, first["id"], "undo-first")
    assert reversed_payout.status_code == 200
    assert reversed_payout.json()["related_operation_id"] == first["id"]
    transferred = state(session_factory, scenario)
    assert transferred.due_kopecks == transferred.advance_kopecks == 0

    reversed_credit = reverse(client, credit["id"], "undo-credit")
    assert reversed_credit.status_code == 200
    assert reversed_credit.json()["related_operation_id"] == credit["id"]
    assert reverse(client, credit["id"], "undo-credit").json() == reversed_credit.json()
    remaining = state(session_factory, scenario)
    assert remaining.advance_kopecks == 100_000
    assert (
        remaining.due_kopecks
        == remaining.overpayment_kopecks
        == remaining.unreconciled_debit_kopecks
        == 0
    )
    assert reverse(client, second["id"], "undo-last-advance").status_code == 200
    final = state(session_factory, scenario)
    assert final.balance_kopecks == final.due_kopecks == final.advance_kopecks == 0


def test_linked_reversals_keep_reason_for_unpaid_debit(
    client, scenario, session_factory
):
    credit = adjustment(client, scenario, 1000, "credit").json()
    debit = adjustment(client, scenario, -1000, "debit").json()
    assert reverse(client, credit["id"], "undo-credit").status_code == 200
    pending = state(session_factory, scenario)
    assert pending.unreconciled_debit_kopecks == 1000 and not pending.overpayments
    assert str(pending.unreconciled_debits[0].operation_id) == debit["id"]
    assert reverse(client, debit["id"], "undo-debit").status_code == 200
    resolved = state(session_factory, scenario)
    assert resolved.due_kopecks == resolved.unreconciled_debit_kopecks == 0


def test_payout_reversal_releases_the_credit_it_inherited(
    client, scenario, session_factory
):
    first = adjustment(client, scenario, 90_000, "credit-a").json()
    other = adjustment(client, scenario, 50_000, "credit-b").json()
    settlement = quote_and_post(client, scenario, 80_000, "paid-a")
    assert settlement["payout_settlement_kopecks"] == 80_000
    undo_first = reverse(client, first["id"], "undo-a")
    assert undo_first.status_code == 200
    assert [
        (str(row.operation_id), row.amount_kopecks)
        for row in state(session_factory, scenario).overpayments
    ] == [(undo_first.json()["id"], 30_000)]
    advance = quote_and_post(client, scenario, 60_000, "advance", resource="advances")
    assert advance["payout_advance_kopecks"] == 60_000
    assert reverse(client, settlement["id"], "undo-paid-a").status_code == 200
    intermediate = state(session_factory, scenario)
    assert intermediate.advance_kopecks == 10_000 and not intermediate.overpayments
    undo_other = reverse(client, other["id"], "undo-b")
    assert undo_other.status_code == 200
    assert reverse(client, other["id"], "undo-b").json() == undo_other.json()
    remaining = state(session_factory, scenario)
    assert remaining.advance_kopecks == 60_000 and not remaining.overpayments
    assert remaining.due_kopecks == remaining.unreconciled_debit_kopecks == 0

    day = ended_workday(client, scenario)
    report_tips(client, day, 35_000)
    after_shift = state(session_factory, scenario)
    assert (after_shift.due_kopecks, after_shift.advance_kopecks) == (0, 25_000)
    assert not after_shift.overpayments and not after_shift.unreconciled_debits
    with session_factory() as session:
        operations = session.scalars(
            select(FinanceOperation)
            .where(FinanceOperation.organization_id == scenario.organization_id)
            .order_by(FinanceOperation.sequence)
        ).all()
        assert [row.amount_kopecks for row in operations] == [
            90_000,
            50_000,
            -80_000,
            -90_000,
            -60_000,
            80_000,
            -50_000,
            35_000,
        ]
        assert operations[2].payout_settlement_kopecks == 80_000
        assert operations[4].payout_advance_kopecks == 60_000


def test_paid_credit_reversal_attributes_excess_to_its_own_payment(
    client, scenario, session_factory
):
    assert opening(client, scenario, 20_000).status_code == 200
    unrelated = quote_and_post(client, scenario, 20_000, "earlier-settlement")
    credit = adjustment(client, scenario, 60_000, "paid-credit").json()
    tied = quote_and_post(client, scenario, 60_000, "credit-settlement")
    reversal = reverse(client, credit["id"], "undo-paid-credit")
    assert reversal.status_code == 200
    assert reverse(client, unrelated["id"], "undo-earlier").status_code == 200
    after_unrelated = state(session_factory, scenario)
    assert (after_unrelated.due_kopecks, after_unrelated.overpayment_kopecks) == (
        20_000,
        60_000,
    )
    assert str(after_unrelated.overpayments[0].operation_id) == reversal.json()["id"]
    assert reverse(client, tied["id"], "undo-tied").status_code == 200
    final = state(session_factory, scenario)
    assert final.due_kopecks == 20_000 and not final.overpayments
    assert not final.unreconciled_debits and not final.advance_kopecks


@pytest.mark.parametrize("reverse_cash_first", [False, True])
def test_paid_credit_and_independent_debit_keep_separate_causes(
    client, scenario, session_factory, reverse_cash_first
):
    credit = adjustment(client, scenario, 90_000, "credit").json()
    paid = quote_and_post(client, scenario, 90_000, "paid")
    debit = adjustment(client, scenario, -90_000, "independent-debit").json()
    quote_and_post(client, scenario, 60_000, "advance", resource="advances")
    if reverse_cash_first:
        assert reverse(client, paid["id"], "undo-paid").status_code == 200
        after_cash = state(session_factory, scenario)
        assert (after_cash.advance_kopecks, after_cash.overpayment_kopecks) == (
            60_000,
            0,
        )
    void_credit = reverse(client, credit["id"], "undo-credit")
    assert void_credit.status_code == 200
    after_credit = state(session_factory, scenario)
    assert [
        (str(row.operation_id), row.amount_kopecks)
        for row in (after_credit.unreconciled_debits)
    ] == [(debit["id"], 90_000)]
    if not reverse_cash_first:
        assert [
            (str(row.operation_id), row.amount_kopecks)
            for row in (after_credit.overpayments)
        ] == [(void_credit.json()["id"], 90_000)]
        assert reverse(client, paid["id"], "undo-paid").status_code == 200
    assert reverse(client, debit["id"], "undo-debit").status_code == 200
    remaining = state(session_factory, scenario)
    assert (
        remaining.due_kopecks,
        remaining.advance_kopecks,
        remaining.overpayment_kopecks,
        remaining.unreconciled_debit_kopecks,
    ) == (0, 60_000, 0, 0)


def test_replay_preserves_intentional_advances_through_varied_linked_reversals():
    rng = Random(506_841)

    def exercise(account: tuple[UUID, UUID]) -> None:
        journal: list[FinanceOperation] = []
        active: dict[UUID, FinanceOperation] = {}

        def append(kind: str, amount: int, **facts) -> FinanceOperation:
            sequence = len(journal) + 1
            row = FinanceOperation(
                id=UUID(int=sequence),
                organization_id=account[0],
                employee_id=account[1],
                sequence=sequence,
                kind=kind,
                amount_kopecks=amount,
                **facts,
            )
            journal.append(row)
            if kind != "reversal":
                active[row.id] = row
            return row

        def cancel(identifier: UUID) -> None:
            source = active.pop(identifier)
            append("reversal", -source.amount_kopecks, related_operation_id=source.id)

        def payout(amount: int, due: int) -> FinanceOperation:
            settlement = min(amount, due)
            return append(
                "payout",
                -amount,
                payout_total_kopecks=amount,
                payout_settlement_kopecks=settlement,
                payout_advance_kopecks=amount - settlement,
            )

        def buckets():
            state = fold_balance(journal)
            actual_cash = sum(row.payout_total_kopecks or 0 for row in active.values())
            intentional_cash = sum(
                row.payout_advance_kopecks or 0 for row in active.values()
            )
            assert state.balance_kopecks == sum(
                row.amount_kopecks for row in active.values()
            )
            assert state.balance_kopecks == (
                state.due_kopecks
                - state.advance_kopecks
                - state.overpayment_kopecks
                - state.unreconciled_debit_kopecks
            )
            assert state.advance_kopecks <= intentional_cash
            assert state.advance_kopecks + state.overpayment_kopecks <= actual_cash
            assert not (state.due_kopecks and state.advance_kopecks)
            assert all(
                item.operation_id in active for item in state.unreconciled_debits
            )
            return state

        retained = payout(rng.randint(1, 150), due=0).id
        for _ in range(30):
            current = buckets()
            choice = rng.randrange(5)
            choices = [identifier for identifier in active if identifier != retained]
            amount = rng.randint(1, 160)
            if choice == 0 and choices:
                cancel(rng.choice(choices))
            elif choice <= 2:
                append("adjustment", amount if choice == 1 else -amount)
            else:
                payout(amount, current.due_kopecks)
        removable = [
            row.id
            for row in active.values()
            if row.kind != "payout" or row.payout_settlement_kopecks
        ]
        rng.shuffle(removable)
        for identifier in removable:
            cancel(identifier)
            buckets()

        advances = sum(row.payout_advance_kopecks for row in active.values())
        remaining = buckets()
        assert remaining.advance_kopecks == advances
        assert (
            remaining.due_kopecks
            == remaining.overpayment_kopecks
            == remaining.unreconciled_debit_kopecks
            == 0
        )
        assert fold_balance(reversed(journal)) == remaining
        earned = advances // 2 + 1
        append("accrual", earned)
        after = fold_balance(journal)
        assert after.due_kopecks == 0
        assert after.advance_kopecks == advances - earned
        assert not after.overpayments and not after.unreconciled_debits

    for example in range(120):
        exercise((UUID(int=1), UUID(int=example + 10)))


@pytest.mark.parametrize("same_key", [False, True])
def test_two_concurrent_registrations_share_one_account_revision(
    app, scenario, client, session_factory, same_key
):
    assert opening(client, scenario, 100_000).status_code == 200
    path = f"{scenario.master}/payouts"
    request = {"amount_kopecks": 75_000}
    token = client.post(f"{path}/preview", json=request).json()["preview_token"]
    barrier = Barrier(2)

    def pay(index):
        with TestClient(app, headers=HEADERS) as contender:
            login(contender, scenario)
            barrier.wait(timeout=10)
            return contender.post(
                path,
                json={
                    **request,
                    "key": "same" if same_key else f"pay-{index}",
                    "preview_token": token,
                },
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(pay, range(2)))
    assert sorted(result.status_code for result in results) == (
        [200, 200] if same_key else [200, 409]
    )
    if same_key:
        assert results[0].json()["id"] == results[1].json()["id"]
    else:
        rejected = next(result for result in results if result.status_code == 409)
        assert rejected.json()["error"]["code"] == "finance_preview_stale"
    remaining = state(session_factory, scenario)
    assert remaining.revision == 2 and remaining.due_kopecks == 25_000


def test_violation_approval_and_separate_financial_compensation(
    client, scenario, session_factory, monkeypatch
):
    arrival = datetime.now(UTC) - timedelta(minutes=5)
    monkeypatch.setattr(attendance, "utc_now", lambda: arrival)
    with session_factory.begin() as session:
        session.add(
            WorkShift(
                organization_id=scenario.organization_id,
                branch_id=scenario.branch_id,
                employee_id=scenario.employee_id,
                starts_at=arrival - timedelta(minutes=10),
                ends_at=arrival + timedelta(hours=2),
            )
        )
    assert opening(client, scenario, 50_000).status_code == 200
    login(client, scenario, Role.MASTER)
    started = client.post(
        "/api/v1/workdays/check-in",
        json={"branch_id": str(scenario.branch_id), "request_id": str(uuid4())},
    )
    assert started.status_code == 200, started.json()
    day = started.json()
    path = f"/api/v1/workdays/{day['id']}/violations"
    violation = day["violations"][0]
    request = {"reason": "Факт проверен", "decision": "confirm"}
    login(client, scenario, Role.ADMIN)
    assert client.post(f"{path}/late/review", json=request).status_code == 200
    assert (
        adjustment(
            client, scenario, -20_000, "admin-late", violation_id=violation["id"]
        ).status_code
        == 403
    )
    assert state(session_factory, scenario).due_kopecks == 50_000
    login(client, scenario)
    assert (
        adjustment(
            client, scenario, -123, "incorrect-late", violation_id=violation["id"]
        ).status_code
        == 422
    )
    applied = adjustment(
        client, scenario, -20_000, "confirmed-late", violation_id=violation["id"]
    )
    assert applied.status_code == 200, applied.json()
    assert applied.json()["workday_id"] == day["id"]
    assert (
        adjustment(
            client, scenario, -20_000, "duplicate-late", violation_id=violation["id"]
        ).status_code
        == 409
    )
    assert state(session_factory, scenario).due_kopecks == 30_000

    login(client, scenario, Role.ADMIN)
    assert (
        client.post(
            f"{path}/late/review", json={**request, "decision": "cancel"}
        ).status_code
        == 200
    )
    assert reverse(client, applied.json()["id"]).status_code == 403
    assert state(session_factory, scenario).due_kopecks == 30_000
    with session_factory() as session:
        pending = pending_violation_reversals(
            session, organization_id=scenario.organization_id
        )
        assert [str(row.id) for row in pending] == [applied.json()["id"]]

    login(client, scenario)
    assert reverse(client, applied.json()["id"]).status_code == 200
    assert state(session_factory, scenario).due_kopecks == 50_000
    with session_factory() as session:
        assert (
            pending_violation_reversals(
                session, organization_id=scenario.organization_id
            )
            == []
        )
        assert session.scalar(select(func.count()).select_from(FinanceOperation)) == 3

    login(client, scenario, Role.ADMIN)
    badge = client.post(f"{path}/badge/review", json=request)
    assert badge.status_code == 200
    badge_id = next(
        item["id"] for item in badge.json()["violations"] if item["kind"] == "badge"
    )
    assert state(session_factory, scenario).due_kopecks == 50_000
    login(client, scenario)
    other_master = client.post(
        f"{API}/masters/{scenario.another_employee_id}/adjustments",
        json={
            "key": "other-badge",
            "reason": "Проверка",
            "amount_kopecks": -3500,
            "violation_id": badge_id,
        },
    )
    assert other_master.status_code == 404
    badge_adjustment = adjustment(
        client, scenario, -3500, "badge", violation_id=badge_id
    )
    assert badge_adjustment.status_code == 200
    assert badge_adjustment.json()["amount_kopecks"] == -3500
    assert state(session_factory, scenario).due_kopecks == 46_500


def test_money_scope_and_database_immutability(client, scenario, session_factory):
    out = f"{API}/masters/{scenario.foreign_employee_id}"
    assert (
        client.post(f"{out}/payouts/preview", json={"amount_kopecks": 100}).status_code
        == 404
    )
    for role in (Role.MASTER, Role.ADMIN):
        login(client, scenario, role)
        assert opening(client, scenario, 100).status_code == 403
        assert (
            client.post(
                f"{scenario.master}/payouts/preview", json={"amount_kopecks": 100}
            ).status_code
            == 403
        )
    login(client, scenario)
    result = opening(client, scenario, 100)
    assert result.status_code == 200
    row = result.json()
    with pytest.raises(IntegrityError) as invalid, session_factory.begin() as session:
        session.add(
            FinanceOperation(
                organization_id=scenario.organization_id,
                employee_id=scenario.employee_id,
                sequence=2,
                kind="reversal",
                amount_kopecks=-101,
                effective_at=datetime.now(UTC),
                actor_account_id=UUID(row["actor_account_id"]),
                idempotency_key="test-invalid-link",
                request_digest="0" * 64,
                reason="Учебная проверка",
                related_operation_id=UUID(row["id"]),
            )
        )
    assert invalid.value.orig.sqlstate == "23514"
    for statement in (
        update(FinanceOperation).values(reason="Изменение"),
        delete(FinanceOperation),
        text("TRUNCATE finance_operations"),
    ):
        with pytest.raises(IntegrityError) as error, session_factory.begin() as session:
            session.execute(statement)
        assert error.value.orig.sqlstate == "23514"
    assert state(session_factory, scenario).due_kopecks == 100
