"""Exercise the normal finance router on real, isolated PostgreSQL with synthetic facts."""

import csv
import io
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, text

from barberopt.auth.models import Account, Role
from barberopt.auth.security import password_hasher
from barberopt.config import Settings
from barberopt.finance import read_api
from barberopt.finance.accrual import accrue_confirmed_report
from barberopt.finance.ledger import append_operation
from barberopt.finance.models import FinanceOperation
from barberopt.inventory.camouflage_procedure_schemas import (
    PhysicalOpening,
    ProcedureView,
    RewardResult,
)
from barberopt.main import create_app
from barberopt.organizations.models import Branch, Organization
from barberopt.scheduling.report_earnings import calculate_earnings
from barberopt.scheduling.report_models import WorkdayReportRule, WorkdayReportVersion
from barberopt.scheduling.report_schemas import (
    ReportCamouflage,
    ReportRuleView,
    ReportSale,
    ReportService,
    ReportWindow,
    WorkdayReportSnapshot,
)
from barberopt.scheduling.workday_inventory_schemas import WorkdaySaleFact
from barberopt.scheduling.workday_models import Workday
from barberopt.staff.models import Employee, EmployeeBranch

API = "/api/v1/finance"
DATE = "2026-03-29"
MARCH = {"period": "month", "anchor_date": DATE}
CASH_TIME = datetime(2026, 3, 29, 12, tzinfo=UTC)
FORMULA_TEXT = " \ufeff=1+1"


@dataclass(frozen=True)
class Example:
    org_id: UUID
    owner_id: UUID
    master_id: UUID
    master_account: UUID
    advance_id: UUID
    archived_id: UUID
    branches: tuple[UUID, UUID, UUID]
    feb_day: UUID
    revised_day: UUID
    next_day: UUID
    legacy_day: UUID
    draft_day: UUID
    foreign_employee: UUID
    foreign_branch: UUID
    foreign_day: UUID
    primary_payout_id: UUID
    password: str = field(repr=False)


def _account(
    session, org, role, email, password_hash, employee_id=None, archived=False
):
    row = Account(
        organization_id=org.id,
        role=role,
        email=email,
        password_hash=password_hash,
        employee_id=employee_id,
        disabled_at=CASH_TIME if archived else None,
    )
    session.add(row)
    session.flush()
    return row


def _employee(session, org, name):
    row = Employee(organization_id=org.id, name=name)
    session.add(row)
    session.flush()
    return row


def _workday(session, org, branch, employee, actor, start):
    row = Workday(
        organization_id=org.id,
        branch_id=branch.id,
        employee_id=employee.id,
        checked_in_by_account_id=actor.id,
        checked_in_at=start,
        ended_at=start + timedelta(hours=4),
        timezone=org.timezone,
    )
    session.add(row)
    session.flush()
    return row


def _haircut(actor, client, amount, *, observed=False, occurrence_id=None):
    occurrence_id = occurrence_id or uuid4()
    return ReportService(
        occurrence_id=occurrence_id,
        client_id=client,
        actor_account_id=actor.id,
        origin="dikidi" if observed else "manual",
        name="Учебная услуга",
        category="haircut",
        quantity=1,
        gross_kopecks=amount,
        source_line_id=occurrence_id if observed else None,
    )


def _camouflage(day, actor, client):
    reward = RewardResult(
        service_price_kopecks=100_000, status="calculated", reward_kopecks=31_500
    )
    return ReportCamouflage(
        procedure=ProcedureView(
            id=uuid4(),
            occurrence_id=uuid4(),
            branch_id=day.branch_id,
            employee_id=day.employee_id,
            confirmed_by_account_id=actor.id,
            occurred_at=day.checked_in_at,
            confirmed_at=day.ended_at,
            dye_product_id=uuid4(),
            developer_product_id=uuid4(),
            shade="учебный оттенок",
            dikidi=None,
            initial_opening=PhysicalOpening(),
            initial_shortages=[],
            status="reconciliation_required",
            posting=None,
            rule={
                "system": "kondor",
                "procedure_kind": "beard",
                "version": 1,
                "effective_at": day.checked_in_at,
                "dye_ml": 4,
                "developer_ml": 4,
                "fixed_deduction_kopecks": 30_000,
                "reward_rate_bps": 4_500,
            },
            reward=reward,
        ),
        client_id=client,
        source_line_id=None,
        report_reward=reward,
        amount_source="inventory_procedure",
    )


def _sale(day, actor, gross):
    return ReportSale(
        fact=WorkdaySaleFact(
            id=uuid4(),
            operation_id=uuid4(),
            branch_id=day.branch_id,
            employee_id=day.employee_id,
            actor_account_id=actor.id,
            product_id=uuid4(),
            quantity=1,
            gross_kopecks=gross,
            suggested_unit_price_kopecks=None,
            occurred_at=day.checked_in_at,
            recorded_at=day.ended_at,
            source="reported",
            status="posted",
        ),
        gross_kopecks=gross,
        amount_source="inventory_sale",
    )


def _report(
    session,
    day,
    actor,
    services,
    *,
    tips=0,
    camouflages=(),
    sales=(),
    version=1,
    legacy=False,
    reasons=(),
    post=True,
):
    current_rule = session.get(WorkdayReportRule, (day.organization_id, 1))
    if current_rule is None:
        current_rule = WorkdayReportRule(
            organization_id=day.organization_id,
            version=1,
            effective_at=datetime(2026, 1, 1, tzinfo=UTC),
            haircut_rate_bps=4_500,
            sale_rate_bps=1_000,
        )
        session.add(current_rule)
        session.flush()
    rule = ReportRuleView.model_validate(current_rule, from_attributes=True)
    totals = calculate_earnings(
        services,
        list(camouflages),
        list(sales),
        rule=rule,
        tips=tips,
        services_complete=True,
        sales_complete=True,
    )
    snapshot = WorkdayReportSnapshot(
        window=ReportWindow(
            workday_id=day.id,
            branch_id=day.branch_id,
            employee_id=day.employee_id,
            timezone=day.timezone,
            begins_at=day.checked_in_at,
            ends_at=day.ended_at,
            local_start_date=day.checked_in_at.date(),
            local_end_date=day.ended_at.date(),
        ),
        rule=rule,
        services=services,
        camouflages=list(camouflages),
        sales=list(sales),
        corrections=[],
        excluded_source_line_ids=[],
        services_complete=True,
        sales_complete=True,
        totals=totals,
        review_reasons=list(reasons),
        stock_reconciliation_required=bool(camouflages),
    ).model_dump(mode="json", exclude={"finance_enrolled"})
    if not legacy:
        snapshot["finance_enrolled"] = True
    row = WorkdayReportVersion(
        organization_id=day.organization_id,
        workday_id=day.id,
        version=version,
        actor_account_id=actor.id,
        created_at=day.ended_at + timedelta(minutes=version),
        rule_version=rule.version,
        state="review_required" if reasons else "complete",
        submission_key=uuid4().hex,
        request_digest="f" * 64,
        revision_reason="сверка фактических услуг" if version > 1 else None,
        source_snapshot={"coverage": "unavailable"},
        confirmation={},
        snapshot=snapshot,
    )
    session.add(row)
    session.flush()
    if post and not legacy and not reasons:
        accrue_confirmed_report(session, actor, day, row)
    return row


def _payout(session, org_id, employee_id, owner_id, amount, advance=0):
    return append_operation(
        session,
        organization_id=org_id,
        employee_id=employee_id,
        kind="payout",
        actor_account_id=owner_id,
        amount_kopecks=-amount,
        effective_at=CASH_TIME,
        idempotency_key=uuid4().hex,
        request_digest="a" * 64,
        payout_total_kopecks=amount,
        payout_settlement_kopecks=amount - advance,
        payout_advance_kopecks=advance,
    )


@pytest.fixture
def example(session_factory) -> Example:
    password = token_urlsafe(27)
    encoded = password_hasher.hash(password)
    with session_factory.begin() as session:
        org = Organization(slug="finance-one", name="Сеть 1", timezone="Europe/Madrid")
        other = Organization(
            slug="finance-two", name="Сеть 2", timezone="Europe/Moscow"
        )
        session.add_all((org, other))
        session.flush()
        first, second, third = (
            Branch(organization_id=org.id, code=f"f-{index}", name=f"Филиал {index}")
            for index in range(1, 4)
        )
        foreign = Branch(
            organization_id=other.id, code="foreign", name="Отдельный филиал"
        )
        session.add_all((first, second, third, foreign))
        session.flush()
        master = _employee(session, org, "Учебный мастер")
        archived = _employee(session, org, "Архивный мастер")
        advanced = _employee(session, org, "Мастер с авансом")
        foreign_master = _employee(session, other, "Чужой мастер")
        owner = _account(session, org, Role.OWNER, "fin-owner@barberopt.test", encoded)
        foreign_owner = _account(
            session, other, Role.OWNER, "fin-foreign@barberopt.test", encoded
        )
        _account(session, org, Role.ADMIN, "fin-admin@barberopt.test", encoded)
        actor = _account(
            session, org, Role.MASTER, "fin-master@barberopt.test", encoded, master.id
        )
        former_actor = _account(
            session,
            org,
            Role.MASTER,
            "fin-archived@barberopt.test",
            encoded,
            archived.id,
            archived=True,
        )
        _account(
            session,
            org,
            Role.MASTER,
            "fin-advance@barberopt.test",
            encoded,
            advanced.id,
        )
        session.add_all(
            (
                EmployeeBranch(
                    organization_id=org.id, branch_id=first.id, employee_id=master.id
                ),
                EmployeeBranch(
                    organization_id=org.id, branch_id=third.id, employee_id=master.id
                ),
                EmployeeBranch(
                    organization_id=org.id, branch_id=third.id, employee_id=advanced.id
                ),
            )
        )
        visit_a, visit_b = uuid4(), uuid4()
        feb = _workday(
            session, org, first, master, actor, datetime(2026, 2, 20, 10, tzinfo=UTC)
        )
        _report(session, feb, actor, [_haircut(actor, visit_a, 160_000)], tips=3_000)
        day = _workday(
            session,
            org,
            second,
            master,
            actor,
            datetime(2026, 3, 28, 23, 15, tzinfo=UTC),
        )
        ordinary = [
            _haircut(actor, visit_a, 120_000),
            _haircut(actor, visit_b, 150_000),
        ]
        camouflages = [_camouflage(day, actor, visit_b)]
        sales = [_sale(day, actor, 60_000), _sale(day, actor, 40_000)]
        _report(
            session,
            day,
            actor,
            ordinary,
            tips=25_000,
            camouflages=camouflages,
            sales=sales,
        )
        more = camouflages + [
            _camouflage(day, actor, None).model_copy(
                update={
                    "report_reward": RewardResult(
                        service_price_kopecks=None,
                        status="unknown_price",
                        reward_kopecks=None,
                    )
                }
            )
        ]
        _report(
            session,
            day,
            actor,
            [*ordinary, _haircut(actor, uuid4(), None)],
            version=2,
            reasons=(
                "service_amount_unconfirmed",
                "clients_unknown",
                "earnings_incomplete",
            ),
            tips=25_400,
            camouflages=more,
            sales=sales,
        )
        next_day = _workday(
            session, org, third, master, actor, datetime(2026, 3, 29, 22, tzinfo=UTC)
        )
        _report(session, next_day, actor, [_haircut(actor, visit_a, 150_000)])
        legacy = _workday(
            session,
            org,
            first,
            archived,
            former_actor,
            datetime(2026, 3, 18, 12, tzinfo=UTC),
        )
        _report(
            session,
            legacy,
            former_actor,
            [_haircut(former_actor, uuid4(), 100_000)],
            legacy=True,
        )
        draft = _workday(
            session, org, first, master, actor, datetime(2026, 3, 31, 12, tzinfo=UTC)
        )
        foreign_day = _workday(
            session, other, foreign, foreign_master, foreign_owner, CASH_TIME
        )
        _report(
            session,
            foreign_day,
            foreign_owner,
            [_haircut(foreign_owner, uuid4(), 500_000)],
        )
        primary_payout = _payout(session, org.id, master.id, owner.id, 100_000)
        _payout(session, org.id, advanced.id, owner.id, 200_000, advance=200_000)
        append_operation(
            session,
            organization_id=org.id,
            employee_id=master.id,
            kind="adjustment",
            amount_kopecks=5_000,
            effective_at=CASH_TIME + timedelta(days=2),
            actor_account_id=owner.id,
            idempotency_key=uuid4().hex,
            request_digest="b" * 64,
            reason=FORMULA_TEXT,
        )
        # The branch attachment changed after the historical shift.
        session.execute(
            delete(EmployeeBranch).where(
                EmployeeBranch.organization_id == org.id,
                EmployeeBranch.employee_id == master.id,
                EmployeeBranch.branch_id == first.id,
            )
        )
        return Example(
            org.id,
            owner.id,
            master.id,
            actor.id,
            advanced.id,
            archived.id,
            (first.id, second.id, third.id),
            feb.id,
            day.id,
            next_day.id,
            legacy.id,
            draft.id,
            foreign_master.id,
            foreign.id,
            foreign_day.id,
            primary_payout.id,
            password,
        )


@pytest.fixture
def client(postgres_url):
    app = create_app(Settings(database_url=postgres_url, environment="local"))
    with TestClient(app, headers={"X-Barberopt-Request": "1"}) as client:
        yield client


def _login(client, example, who="owner"):
    client.cookies.clear()
    response = client.post(
        "/api/v1/auth/login",
        json={
            "email": f"fin-{who}@barberopt.test",
            "password": example.password,
        },
    )
    assert response.status_code == 200


def _get(client, route, **params):
    response = client.get(API + route, params=params)
    assert response.status_code == 200, (route, response.text)
    return response.json()


def test_overview_keeps_period_and_balances_separate(client, example):
    _login(client, example)
    view = _get(client, "/overview", **MARCH)
    earnings = view["earnings"]
    assert earnings["status_counts"] == {
        "accrual_pending": 0,
        "legacy_unposted": 1,
        "not_confirmed": 1,
        "review_required": 1,
        "posted": 1,
    }
    assert earnings["confirmed_amounts"]["services_kopecks"] == 620_000
    assert earnings["confirmed_amounts"]["sales_kopecks"] == 100_000
    assert (
        earnings["confirmed_amounts"]["barbershop_share_before_expenses_kopecks"]
        == 444_500
    )
    assert earnings["confirmed_amounts"]["tips_kopecks"] == 25_000
    assert earnings["confirmed_service_quantity"] == 5
    assert earnings["posted_earnings_kopecks"] == 255_500
    assert earnings["preliminary_known_earnings_kopecks"] == 188_400
    assert earnings["confirmed_amounts_complete"] is False
    assert earnings["visits"]["known_visits"] == 4
    assert earnings["visits"]["services_without_visit"] == 0
    assert earnings["visits"]["known_visits_with_unknown_prices"] == 0
    assert earnings["visits"]["latest_reports"] == {
        "known_visits": 5,
        "known_visits_with_unknown_prices": 1,
        "services_without_visit": 1,
    }
    assert earnings["visits"]["priced_visits"] == 4
    assert earnings["visits"]["average_service_check_kopecks"] == 155_000
    assert view["all_time_balance_for_scoped_employees"] == {
        "employee_count": 3,
        "basis": "recorded_finance_operations",
        "due_kopecks": 235_500,
        "advance_kopecks": 200_000,
        "overpayment_kopecks": 0,
        "unreconciled_debit_kopecks": 0,
    }
    assert view["ledger_activity"]["registered_payouts_kopecks"] == 300_000
    assert view["ledger_activity"]["adjustments_kopecks"] == 5_000
    assert {row["branch_id"] for row in view["branches"]} == set(
        map(str, example.branches)
    )
    branch = _get(client, "/overview", branch_id=example.branches[1], **MARCH)
    assert branch["earnings"]["posted_earnings_kopecks"] == 188_000
    assert branch["all_time_balance_for_scoped_employees"]["due_kopecks"] == 235_500
    assert branch["ledger_activity"]["registered_payouts_kopecks"] is None
    assert branch["ledger_activity"]["adjustments_kopecks"] is None


def test_local_dst_boundaries_shift_details_and_business_category_filters(
    client, example
):
    _login(client, example)
    query = {"period": "day", "anchor_date": DATE}
    result = _get(client, "/overview", **query)
    assert result["period"]["starts_at"] == "2026-03-28T23:00:00Z"
    assert result["period"]["ends_before"] == "2026-03-29T22:00:00Z"
    assert result["earnings"]["posted_earnings_kopecks"] == 188_000
    assert result["ledger_activity"]["registered_payouts_kopecks"] == 300_000
    assert result["earnings"]["visits"]["priced_visits"] == 2
    assert result["earnings"]["visits"]["average_service_check_kopecks"] == 185_000
    day = _get(client, f"/earnings/{example.revised_day}")
    assert day["local_work_date"] == DATE
    assert day["status"] == "review_required"
    assert day["posted_report_version"] == day["confirmed"]["version"] == 1
    assert day["posted_earnings_kopecks"] == 188_000
    assert day["preliminary"]["version"] == 2
    assert day["preliminary"]["known_earnings_kopecks"] == 188_400
    assert day["preliminary"]["amounts"]["services_kopecks"] is None
    assert "service_amount_unconfirmed" in day["preliminary"]["review_reasons"]
    legacy = _get(client, f"/earnings/{example.legacy_day}")
    assert legacy["status"] == "legacy_unposted"
    assert legacy["posted_earnings_kopecks"] is None
    assert legacy["confirmed"]["amounts"]["earnings_kopecks"] == 45_000
    draft = _get(client, f"/earnings/{example.draft_day}")
    assert draft["confirmed"] is None and draft["preliminary"] is None
    haircut = _get(
        client,
        "/overview",
        category="haircut",
        report_status="review_required",
        **query,
    )
    assert haircut["earnings"]["confirmed_amounts"]["services_kopecks"] == 270_000
    assert haircut["earnings"]["confirmed_amounts"]["sales_kopecks"] is None
    assert haircut["earnings"]["confirmed_amounts"]["tips_kopecks"] is None
    assert haircut["earnings"]["posted_earnings_kopecks"] == 121_500
    assert haircut["earnings"]["preliminary_known_earnings_kopecks"] == 121_500
    assert haircut["ledger_activity"]["registered_payouts_kopecks"] is None
    camo = _get(client, "/overview", category="camouflage", **query)
    assert camo["earnings"]["posted_earnings_kopecks"] == 31_500
    assert (
        camo["earnings"]["confirmed_amounts"][
            "barbershop_share_before_expenses_kopecks"
        ]
        == 68_500
    )
    weekly = _get(client, "/overview", period="week", anchor_date=DATE)
    assert (weekly["period"]["start_date"], weekly["period"]["end_date"]) == (
        "2026-03-23",
        DATE,
    )
    custom = _get(
        client, "/earnings", period="custom", start_date=DATE, end_date="2026-03-30"
    )
    assert {i["workday_id"] for i in custom["items"]} == {
        str(example.revised_day),
        str(example.next_day),
    }
    assert (
        client.get(
            API + "/overview", params={"period": "custom", "start_date": DATE}
        ).status_code
        == 422
    )


def test_ledger_filter_pagination_csv_and_archive(client, example):
    _login(client, example)
    first = _get(client, "/masters", limit=1)
    assert first["total"] == 3 and first["next_offset"] == 1
    assert first["items"][0]["employee_id"] == str(example.master_id)
    archive = _get(client, "/masters", login_status="archived")
    assert [row["employee_id"] for row in archive["items"]] == [
        str(example.archived_id)
    ]
    branch = _get(client, "/masters", branch_id=example.branches[0])
    assert {row["employee_id"] for row in branch["items"]} == {
        str(example.master_id),
        str(example.archived_id),
    }
    card = _get(client, f"/masters/{example.master_id}", **MARCH)
    assert card["master"]["balance"]["due_kopecks"] == 235_500
    assert card["ledger_activity"]["registered_payouts_kopecks"] == 100_000
    assert card["ledger_activity"]["adjustments_kopecks"] == 5_000
    page = _get(client, "/ledger", employee_id=example.master_id, limit=1, **MARCH)
    next_page = _get(
        client,
        "/ledger",
        employee_id=example.master_id,
        limit=1,
        offset=page["next_offset"],
        **MARCH,
    )
    assert page["items"][0]["kind"] == "adjustment"
    assert next_page["items"][0]["workday_id"] == str(example.next_day)
    category = _get(
        client,
        "/ledger",
        category="camouflage",
        report_status="review_required",
        **MARCH,
    )
    assert len(category["items"]) == 1
    assert category["items"][0]["category_amount_kopecks"] == 31_500
    assert category["items"][0]["amount_kopecks"] == 188_000
    payout = _get(
        client,
        "/ledger",
        operation_kind="payout",
        employee_id=example.master_id,
        **MARCH,
    )
    assert [row["id"] for row in payout["items"]] == [str(example.primary_payout_id)]
    assert {
        payout["items"][0][key] for key in ("branch_id", "workday_id", "report_version")
    } == {None}
    export = client.get(API + "/ledger.csv", params={**MARCH, "limit": 1})
    assert export.status_code == 200 and export.headers["x-next-offset"] == "1"
    assert export.headers["cache-control"] == "no-store"
    assert export.headers["content-type"].startswith("text/csv")
    [row] = list(csv.DictReader(io.StringIO(export.text)))
    assert row["reason"] == "'" + FORMULA_TEXT
    assert row["amount_kopecks"] == "5000"
    assert {
        "idempotency_key",
        "request_digest",
        "actor_account_id",
        "email",
    }.isdisjoint(row)


def test_access_roles_and_org_boundaries(client, example):
    assert client.get(API + "/overview").status_code == 401
    _login(client, example)
    for path in (
        f"/masters/{example.foreign_employee}",
        f"/earnings/{example.foreign_day}",
        f"/overview?branch_id={example.foreign_branch}",
        f"/ledger?employee_id={example.foreign_employee}",
        f"/ledger.csv?employee_id={example.foreign_employee}",
        f"/reconciliation?employee_id={example.foreign_employee}",
    ):
        assert client.get(API + path).status_code == 404
    _login(client, example, "admin")
    for path in (
        "/overview",
        "/masters",
        "/earnings",
        "/ledger",
        "/ledger.csv",
        "/reconciliation",
        "/me",
        "/me/ledger",
        f"/me/earnings/{example.revised_day}",
    ):
        assert client.get(API + path).status_code == 403
    _login(client, example, "master")
    for path in (
        "/overview",
        "/masters",
        "/ledger",
        "/reconciliation",
        f"/masters/{example.master_id}",
    ):
        assert client.get(API + path).status_code == 403
    card = _get(client, "/me", **MARCH)
    assert card["master"]["employee_id"] == str(example.master_id)
    assert card["master"]["balance"]["due_kopecks"] == 235_500
    assert [section["period"]["kind"] for section in card["standard_periods"]] == [
        "day",
        "week",
        "month",
    ]
    history = _get(client, "/me/ledger", **MARCH)
    assert {item["employee_id"] for item in history["items"]} == {
        str(example.master_id)
    }
    assert (
        _get(client, f"/me/earnings/{example.feb_day}")["posted_earnings_kopecks"]
        == 75_000
    )
    assert client.get(API + f"/me/earnings/{example.legacy_day}").status_code == 404
    assert client.get(API + f"/me/earnings/{example.foreign_day}").status_code == 404
    for path in (
        "/me",
        "/me/earnings",
        "/me/ledger",
        f"/me/earnings/{example.revised_day}",
    ):
        assert (
            client.get(
                API + path, params={"employee_id": str(example.archived_id)}
            ).status_code
            == 422
        )
    _login(client, example, "foreign")
    other = _get(client, "/overview", **MARCH)
    assert other["earnings"]["posted_earnings_kopecks"] == 225_000
    assert other["all_time_balance_for_scoped_employees"]["employee_count"] == 1


def test_reconciliation_compares_booked_versions_and_flags_only_actual_problems(
    client, example, session_factory
):
    _login(client, example)
    opening = _get(client, "/reconciliation")
    assert opening["total_issues"] == 0
    assert opening["checked_postings"] == 3
    assert (
        opening["legacy_unposted"]
        == opening["review_required"]
        == opening["not_confirmed"]
        == 1
    )
    with session_factory.begin() as session:
        day = session.get(Workday, example.next_day)
        actor = session.get(Account, example.master_account)
        previous = session.scalar(
            select(FinanceOperation).where(FinanceOperation.workday_id == day.id)
        )
        missed = _report(
            session,
            day,
            actor,
            [_haircut(actor, uuid4(), 170_000)],
            version=2,
            post=False,
        )
    reconcile = _get(client, "/reconciliation", employee_id=example.master_id)
    assert [
        (issue["code"], issue["report_version"]) for issue in reconcile["items"]
    ] == [("missing_accrual", 2)]
    with session_factory.begin() as session:
        append_operation(
            session,
            organization_id=example.org_id,
            employee_id=example.master_id,
            kind="accrual_delta",
            amount_kopecks=8000,
            ordinary_reward_kopecks=8000,
            camouflage_reward_kopecks=0,
            sale_reward_kopecks=0,
            tips_kopecks=0,
            effective_at=day.ended_at,
            period_starts_at=day.checked_in_at,
            period_ends_at=day.ended_at,
            actor_account_id=example.owner_id,
            branch_id=day.branch_id,
            workday_id=day.id,
            report_version=missed.version,
            related_operation_id=previous.id,
            idempotency_key=uuid4().hex,
            request_digest="d" * 64,
        )
    bad = _get(client, "/reconciliation", employee_id=example.master_id)
    assert [(issue["code"], issue["report_version"]) for issue in bad["items"]] == [
        ("posting_differs_from_report", 2)
    ]
    assert bad["current_balances"]["due_kopecks"] == 243_500


def test_read_request_keeps_one_snapshot_during_concurrent_payout(
    client, example, session_factory, monkeypatch
):
    _login(client, example)
    real_activity = read_api.ledger_activity

    def record_while_reading(session, scope, kind):
        assert session.scalar(text("SHOW transaction_isolation")) == "repeatable read"
        assert session.scalar(text("SHOW transaction_read_only")) == "on"
        with session_factory.begin() as other:
            _payout(other, example.org_id, example.master_id, example.owner_id, 500)
        return real_activity(session, scope, kind)

    monkeypatch.setattr(read_api, "ledger_activity", record_while_reading)
    first = _get(client, "/overview", employee_id=example.master_id, **MARCH)
    assert first["ledger_activity"]["registered_payouts_kopecks"] == 100_000
    assert first["all_time_balance_for_scoped_employees"]["due_kopecks"] == 235_500
    monkeypatch.setattr(read_api, "ledger_activity", real_activity)
    next_view = _get(client, "/overview", employee_id=example.master_id, **MARCH)
    assert next_view["ledger_activity"]["registered_payouts_kopecks"] == 100_500
    assert next_view["all_time_balance_for_scoped_employees"]["due_kopecks"] == 235_000


def test_visit_metrics_deduplicate_a_source_occurrence_without_merging_manual_visits(
    client, example, session_factory
):
    with session_factory.begin() as session:
        actor = session.get(Account, example.master_account)
        org = session.get(Organization, example.org_id)
        branch = session.get(Branch, example.branches[2])
        employee = session.get(Employee, example.master_id)
        visit, occurrence = uuid4(), uuid4()
        for date in (12, 13):
            day = _workday(
                session,
                org,
                branch,
                employee,
                actor,
                datetime(2026, 4, date, 10, tzinfo=UTC),
            )
            _report(
                session,
                day,
                actor,
                [
                    _haircut(
                        actor, visit, 15_000, observed=True, occurrence_id=occurrence
                    )
                ],
            )
    _login(client, example)
    result = _get(client, "/overview", period="month", anchor_date="2026-04-15")
    assert result["earnings"]["confirmed_amounts"]["services_kopecks"] == 30_000
    assert result["earnings"]["visits"]["known_visits"] == 1
    assert result["earnings"]["visits"]["priced_visit_services_kopecks"] == 15_000
    assert result["earnings"]["visits"]["average_service_check_kopecks"] == 15_000


def test_openapi_exposes_scope_and_csv(client):
    paths = client.get("/openapi.json").json()["paths"]
    public = paths[API + "/overview"]["get"]
    assert {"employee_id", "period", "category", "report_status", "operation_kind"} <= {
        p["name"] for p in public["parameters"]
    }
    self_route = paths[API + "/me/ledger"]["get"]
    assert "employee_id" not in {p["name"] for p in self_route["parameters"]}
    assert (
        "text/csv" in paths[API + "/ledger.csv"]["get"]["responses"]["200"]["content"]
    )


def test_opening_is_unknown_until_explicit_even_with_a_zero_balance(client, example):
    _login(client, example)
    path = f"/masters/{example.archived_id}"
    card = _get(client, path, **MARCH)["master"]
    assert card["balance"]["due_kopecks"] == 0
    assert card["balance"]["basis"] == "recorded_finance_operations"
    assert card["opening_status"] == "not_recorded"
    assert card["opening_operation_id"] is None
    posted = client.post(
        API + path + "/opening",
        json={
            "key": "confirm-synthetic-zero",
            "balance_kopecks": 0,
            "reason": "проверено по учебной ведомости",
        },
    )
    assert posted.status_code == 200
    opening_id = posted.json()["id"]
    rows = _get(client, "/masters", login_status="archived")["items"]
    assert rows[0]["opening_status"] == "recorded"
    assert rows[0]["opening_operation_id"] == opening_id
    assert rows[0]["balance"]["due_kopecks"] == 0
    reversal = client.post(
        API + f"/operations/{opening_id}/reverse",
        json={
            "key": "reverse-synthetic-zero",
            "reason": "учебная ведомость требует уточнения",
        },
    )
    assert reversal.status_code == 200
    card = _get(client, path, **MARCH)["master"]
    assert card["opening_status"] == "reversed"
    assert card["opening_operation_id"] == opening_id


def test_current_buckets_show_overpayment_and_new_payable_separately(
    client, example, session_factory
):
    with session_factory.begin() as session:
        _payout(session, example.org_id, example.master_id, example.owner_id, 235_500)
        actor = session.get(Account, example.master_account)
        original = session.get(Workday, example.next_day)
        _report(session, original, actor, [_haircut(actor, uuid4(), 0)], version=2)
        org = session.get(Organization, example.org_id)
        branch = session.get(Branch, example.branches[2])
        employee = session.get(Employee, example.master_id)
        next_day = _workday(
            session, org, branch, employee, actor, datetime(2026, 4, 12, 10, tzinfo=UTC)
        )
        _report(session, next_day, actor, [_haircut(actor, uuid4(), 100_000)])
    _login(client, example)
    summary = _get(client, "/overview", **MARCH)[
        "all_time_balance_for_scoped_employees"
    ]
    assert summary["due_kopecks"] == 45_000
    assert summary["overpayment_kopecks"] == 67_500
    assert summary["advance_kopecks"] == 200_000
    card = _get(client, f"/masters/{example.master_id}", **MARCH)["master"]["balance"]
    assert card["balance_kopecks"] == -22_500
    assert card["overpayments"][0]["kind"] == "accrual_delta"
    assert card["overpayments"][0]["reason"] == "сверка фактических услуг"


def test_visit_coverage_separates_partial_prices_from_confirmed_visits(
    client, example, session_factory
):
    with session_factory.begin() as session:
        actor = session.get(Account, example.master_account)
        draft = session.get(Workday, example.draft_day)
        _report(
            session,
            draft,
            actor,
            [_haircut(actor, uuid4(), None)],
            reasons=("service_amount_unconfirmed", "earnings_incomplete"),
        )
        booked = session.get(Workday, example.next_day)
        old = session.scalar(
            select(WorkdayReportVersion).where(
                WorkdayReportVersion.organization_id == example.org_id,
                WorkdayReportVersion.workday_id == booked.id,
            )
        )
        [line] = old.snapshot["services"]
        line = ReportService.model_validate(line).model_copy(
            update={"gross_kopecks": None}
        )
        _report(
            session,
            booked,
            actor,
            [line],
            version=2,
            reasons=("service_amount_unconfirmed", "earnings_incomplete"),
        )
    _login(client, example)
    partial = _get(client, "/overview", period="day", anchor_date="2026-03-31")[
        "earnings"
    ]
    assert partial["confirmed_amounts"]["services_kopecks"] is None
    assert partial["known_services_without_price"] == 1
    visits = partial["visits"]
    latest = {
        "known_visits": 1,
        "known_visits_with_unknown_prices": 1,
        "services_without_visit": 0,
    }
    assert (
        visits["known_visits"]
        == visits["known_visits_with_unknown_prices"]
        == visits["priced_visits"]
        == 0
    )
    assert visits["latest_reports"] == latest
    assert visits["average_service_check_kopecks"] is None and not visits["complete"]

    prior = _get(client, "/overview", period="day", anchor_date="2026-03-30")[
        "earnings"
    ]
    assert prior["posted_earnings_kopecks"] == 67_500
    prior_visits = prior["visits"]
    assert prior_visits["known_visits"] == prior_visits["priced_visits"] == 1
    assert prior_visits["known_visits_with_unknown_prices"] == 0
    assert prior_visits["average_service_check_kopecks"] == 150_000
    assert prior_visits["latest_reports"] == latest
    assert not prior_visits["complete"]
