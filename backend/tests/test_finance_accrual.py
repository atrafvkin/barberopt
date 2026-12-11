"""Financial effects of real report confirmation and inventory facts on PostgreSQL."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_workday_inventory import (
    INVENTORY,
    WORKDAYS,
    camouflage,
    day_start,
    login,
    report_payload,
    sale,
    send,
    stock_sale,
    workday_sale,
)
from test_workday_inventory import app as app  # noqa: PLC0414 (pytest fixture)
from test_workday_inventory import retail as retail  # noqa: PLC0414 (pytest fixture)
from test_workday_inventory import scenario as scenario  # noqa: PLC0414 (pytest fixture)

from barberopt.auth.models import Role
from barberopt.errors import APIError
from barberopt.finance import accrual
from barberopt.finance.ledger import pending_violation_reversals
from barberopt.finance.models import FinanceOperation
from barberopt.inventory.camouflage_procedure_models import InventoryCamouflageProcedure
from barberopt.inventory.camouflage_stock_models import CamouflageVolumeEvent
from barberopt.inventory.models import InventoryMovement
from barberopt.organizations.models import Branch
from barberopt.scheduling.models import WorkShift
from barberopt.scheduling.report_models import WorkdayReportVersion
from barberopt.staff.models import EmployeeBranch

FINANCE = "/api/v1/finance"
BACKFILL = FINANCE + "/report-accruals/backfill"


def entries(session_factory, scenario):
    with session_factory() as session:
        return session.scalars(
            select(FinanceOperation)
            .where(
                FinanceOperation.organization_id == scenario.organization_id,
                FinanceOperation.employee_id == scenario.employee_id,
            )
            .order_by(FinanceOperation.sequence)
        ).all()


def workday_report(client, day, edit, key, *, reason=None):
    ready = send(client, day + "/report/preview", edit)
    command = report_payload(edit, ready, key, reason=reason)
    return send(client, day + "/report/confirm", command), command


def manual_haircut(gross, *, occurrence=None):
    return {
        "occurrence_id": occurrence or str(uuid4()),
        "client_id": str(uuid4()),
        "name": "синтетическая стрижка",
        "category": "haircut",
        "quantity": 1,
        "gross_kopecks": gross,
    }


def manual_edit(gross=200_000, *, tips=10_000):
    return {
        "tips_kopecks": tips,
        "services_complete": True,
        "manual_services": [manual_haircut(gross)],
    }


def full_shift_before_report(client, scenario, retail):
    day = day_start(client, scenario)
    stock_sale(
        client, sale(scenario.branch, retail.first, 60_000), "finance-sample-sale"
    )
    operation = camouflage(scenario)
    url = INVENTORY + "/camouflage/procedures"
    prepared = send(client, url + "/preview", operation)
    procedure = send(
        client,
        url + "/confirm",
        {
            "procedure": operation,
            "actually_performed": True,
            "physical_receipt_confirmed": True,
            "preview_token": prepared["preview_token"],
        },
    )
    send(client, day + "/finish")
    workday_sale(
        client,
        day,
        sale(scenario.branch, retail.second, 40_000),
        "finance-sample-missed",
    )
    first = manual_haircut(120_000)
    second = manual_haircut(15_0000)
    return day, {
        "services_complete": True,
        "tips_kopecks": 25_000,
        "manual_services": [first, second],
        "camouflage_details": [
            {"procedure_id": procedure["id"], "client_id": first["client_id"]}
        ],
    }


def payout_preview(client, scenario, amount):
    root = f"{FINANCE}/masters/{scenario.employee_id}/payouts"
    payload = {"amount_kopecks": amount, "effective_at": datetime.now(UTC).isoformat()}
    prepared = send(client, root + "/preview", payload)
    return (
        root,
        {**payload, "key": str(uuid4()), "preview_token": prepared["preview_token"]},
        prepared,
    )


def test_control_workday_posts_1880_partial_payout_and_only_missing_sale_delta(
    app, scenario, retail, session_factory
):
    with TestClient(app) as master, TestClient(app) as owner:
        login(master, scenario)
        login(owner, scenario, Role.OWNER)
        day, edit = full_shift_before_report(master, scenario, retail)
        first, replay = workday_report(master, day, edit, "finance-control-v1")
        assert first["snapshot"]["finance_enrolled"]
        assert first["snapshot"]["totals"]["earnings_kopecks"] == 188_000
        assert send(master, day + "/report/confirm", replay) == first
        (booked,) = entries(session_factory, scenario)
        assert booked.kind == "accrual" and booked.amount_kopecks == 188_000
        assert (
            booked.workday_id == UUID(day.rsplit("/", 1)[-1])
            and booked.report_version == 1
        )
        assert booked.branch_id == scenario.branch
        assert booked.ordinary_reward_kopecks == 121_500
        assert booked.camouflage_reward_kopecks == 31_500
        assert booked.sale_reward_kopecks == 10_000
        assert booked.tips_kopecks == 25_000

        url, command, _ = payout_preview(owner, scenario, 100_000)
        payout = send(owner, url, command)
        assert (
            payout["kind"] == "payout"
            and payout["payout_settlement_kopecks"] == 100_000
        )
        assert payout["payout_advance_kopecks"] == 0
        assert (
            sum(row.amount_kopecks for row in entries(session_factory, scenario))
            == 88_000
        )

        # The owner reopens the report for correction, while prior accrual remains payable.
        review, _ = workday_report(
            owner,
            day,
            {"base_version": 1, "services_complete": False},
            "finance-control-review",
            reason="обнаружена пропущенная продажа",
        )
        assert review["state"] == "review_required" and review["version"] == 2
        assert review["snapshot"]["totals"]["earnings_kopecks"] is None
        assert (
            sum(row.amount_kopecks for row in entries(session_factory, scenario))
            == 88_000
        )
        url, stale_payout, _ = payout_preview(owner, scenario, 20_000)
        missed, stock_replay = workday_sale(
            master,
            day,
            sale(scenario.branch, retail.first, 15_0000),
            "finance-correction-sale",
        )
        corrected, repeat = workday_report(
            master,
            day,
            {"base_version": 2, "services_complete": True},
            "finance-control-v3",
            reason="зарегистрирована фактическая продажа",
        )
        assert corrected["snapshot"]["totals"]["earnings_kopecks"] == 203_000
        assert send(master, day + "/report/confirm", repeat) == corrected
        assert send(master, day + "/sales", stock_replay) == missed
        assert send(owner, url, stale_payout, status=409)["error"]
        journal = entries(session_factory, scenario)
        assert [row.amount_kopecks for row in journal] == [188_000, -100_000, 15_000]
        assert sum(row.amount_kopecks for row in journal) == 103_000
        difference = journal[-1]
        assert difference.kind == "accrual_delta" and difference.report_version == 3
        assert difference.related_operation_id == booked.id
        assert difference.sale_reward_kopecks == 15_000
        assert (
            difference.ordinary_reward_kopecks,
            difference.camouflage_reward_kopecks,
            difference.tips_kopecks,
        ) == (0, 0, 0)

    with session_factory() as session:
        sales_count = session.scalar(
            select(func.count())
            .select_from(InventoryMovement)
            .where(InventoryMovement.part == "sale")
        )
        dose = session.scalars(
            select(CamouflageVolumeEvent.delta_ml).where(
                CamouflageVolumeEvent.action == "procedure"
            )
        ).all()
        assert sales_count == 3
        assert sorted(dose) == [-15, -15]
        assert (
            session.scalar(
                select(func.count()).select_from(InventoryCamouflageProcedure)
            )
            == 1
        )


def test_reduced_report_preserves_real_payout_and_records_overpayment(
    app, scenario, session_factory
):
    with TestClient(app) as master, TestClient(app) as owner:
        login(master, scenario)
        login(owner, scenario, Role.OWNER)
        day = day_start(master, scenario)
        send(master, day + "/finish")
        edit = manual_edit()
        original, _ = workday_report(master, day, edit, "overpayment-original")
        assert original["snapshot"]["totals"]["earnings_kopecks"] == 100_000
        url, command, _ = payout_preview(owner, scenario, 100_000)
        payout = send(owner, url, command)
        assert payout["payout_advance_kopecks"] == 0

        # A new owner rate applies to future shifts and leaves this source fixed.
        send(
            owner,
            "/api/v1/workday-report-rules",
            {"haircut_rate_bps": 5_000, "sale_rate_bps": 1_100},
        )
        correction, _ = workday_report(
            owner,
            day,
            {
                "base_version": 1,
                "manual_services": [
                    {**edit["manual_services"][0], "gross_kopecks": 100_000}
                ],
            },
            "overpayment-revised",
            reason="уточнена подтверждённая стоимость услуги",
        )
        assert correction["snapshot"]["rule"]["version"] == 1
        assert correction["snapshot"]["totals"]["earnings_kopecks"] == 55_000
        assert send(owner, url, command) == payout
        rows = entries(session_factory, scenario)
        assert [row.amount_kopecks for row in rows] == [100_000, -100_000, -45_000]
        assert rows[1].id == UUID(payout["id"]) and rows[1].payout_advance_kopecks == 0
        assert rows[2].ordinary_reward_kopecks == -45_000
        assert rows[2].reason == correction["revision_reason"]
        _, _, preview = payout_preview(owner, scenario, 1)
        balance = preview["balance"]
        assert (
            balance["due_kopecks"],
            balance["advance_kopecks"],
            balance["overpayment_kopecks"],
        ) == (0, 0, 45_000)
        assert balance["overpayments"] == [
            {
                "operation_id": str(rows[2].id),
                "amount_kopecks": 45_000,
                "kind": "accrual_delta",
                "reason": correction["revision_reason"],
            }
        ]
        assert (
            preview["payout_settlement_kopecks"] == 0
            and preview["payout_advance_kopecks"] == 1
        )

        # Preserve a new verified version even where correction amounts are unchanged.
        unchanged, _ = workday_report(
            owner,
            day,
            {"base_version": 2},
            "overpayment-reverified",
            reason="повторно проверен источник суммы",
        )
        zero = entries(session_factory, scenario)[-1]
        assert zero.kind == "accrual_delta" and zero.amount_kopecks == 0
        assert (
            zero.report_version == unchanged["version"]
            and zero.related_operation_id == rows[2].id
        )


def test_partial_enrollment_and_confirmed_camouflage_shortage(
    app, scenario, session_factory
):
    with TestClient(app) as master:
        login(master, scenario)
        day = day_start(master, scenario)
        called = camouflage(scenario, opening=False)
        send(master, day + "/finish")
        procedure_preview = send(master, day + "/camouflage/preview", called)
        procedure = send(
            master,
            day + "/camouflage",
            {
                "procedure": called,
                "preview_token": procedure_preview["preview_token"],
                "actually_performed": True,
            },
        )
        assert procedure["status"] == "reconciliation_required"

        edit = {
            **manual_edit(None, tips=0),
            "camouflage_details": [
                {"procedure_id": procedure["id"], "client_id": str(uuid4())}
            ],
        }
        first, _ = workday_report(master, day, edit, "unknown-service-price")
        assert (
            first["state"] == "review_required"
            and first["snapshot"]["finance_enrolled"]
        )
        assert first["snapshot"]["totals"]["earnings_kopecks"] is None
        assert first["snapshot"]["totals"]["known_earnings_kopecks"] == 31_500
        assert entries(session_factory, scenario) == []

        later, replay = workday_report(
            master,
            day,
            {
                "base_version": 1,
                "manual_services": [
                    {**edit["manual_services"][0], "gross_kopecks": 100_000}
                ],
            },
            "known-service-price",
            reason="подтверждена фактическая цена",
        )
        assert (
            later["state"] == "complete"
            and later["snapshot"]["stock_reconciliation_required"]
        )
        assert send(master, day + "/report/confirm", replay) == later
        (entry,) = entries(session_factory, scenario)
        assert entry.report_version == 2 and entry.amount_kopecks == 76_500
        assert entry.camouflage_reward_kopecks == 31_500 and entry.tips_kopecks == 0


def test_real_advance_is_consumed_by_the_next_confirmed_report(
    app, scenario, session_factory
):
    with TestClient(app) as master, TestClient(app) as owner:
        login(master, scenario)
        login(owner, scenario, Role.OWNER)
        first = day_start(master, scenario)
        send(master, first + "/finish")
        initial, _ = workday_report(
            master, first, manual_edit(800_000, tips=40_000), "advance-first-shift"
        )
        assert initial["snapshot"]["totals"]["earnings_kopecks"] == 400_000

        url, command, projection = payout_preview(owner, scenario, 600_000)
        assert projection["payout_settlement_kopecks"] == 400_000
        assert projection["payout_advance_kopecks"] == 200_000
        payout = send(owner, url, {**command, "confirmed_advance_kopecks": 200_000})
        assert payout["payout_total_kopecks"] == 600_000
        _, stale_payment, before = payout_preview(owner, scenario, 30_000)
        assert before["balance"]["due_kopecks"] == 0
        assert before["balance"]["advance_kopecks"] == 200_000

        next_day = day_start(master, scenario)
        send(master, next_day + "/finish")
        next_report, _ = workday_report(
            master, next_day, manual_edit(500_000, tips=25_000), "advance-next-shift"
        )
        assert next_report["snapshot"]["totals"]["earnings_kopecks"] == 250_000
        send(
            owner,
            url,
            {**stale_payment, "confirmed_advance_kopecks": 30_000},
            status=409,
        )
        _, _, after = payout_preview(owner, scenario, 1)
        assert after["balance"]["due_kopecks"] == 50_000
        assert after["balance"]["advance_kopecks"] == 0
        assert after["balance"]["overpayment_kopecks"] == 0
        assert [row.amount_kopecks for row in entries(session_factory, scenario)] == [
            400_000,
            -600_000,
            250_000,
        ]


def test_one_master_three_branches_uses_network_account(app, scenario, session_factory):
    with session_factory.begin() as session:
        third = Branch(
            name="синтетический третий",
            code="finance-third",
            organization_id=scenario.organization_id,
        )
        session.add(third)
        session.flush()
        third_id = third.id
        session.add(
            EmployeeBranch(
                organization_id=scenario.organization_id,
                employee_id=scenario.employee_id,
                branch_id=third.id,
            )
        )

    with TestClient(app) as master, TestClient(app) as owner:
        login(master, scenario)
        login(owner, scenario, Role.OWNER)
        branches = (scenario.branch, scenario.second_branch, third_id)
        for index, branch in enumerate(branches):
            started = send(
                master,
                WORKDAYS + "/check-in",
                {"branch_id": str(branch), "request_id": str(uuid4())},
            )
            day = f"{WORKDAYS}/{started['id']}"
            send(master, day + "/finish")
            workday_report(
                master, day, manual_edit(100_000, tips=0), f"multi-branch-{index}"
            )
        url, command, _ = payout_preview(owner, scenario, 120_000)
        paid = send(owner, url, command)
        assert (
            paid["branch_id"] is None and paid["payout_settlement_kopecks"] == 120_000
        )
        rows = entries(session_factory, scenario)
        assert [row.branch_id for row in rows] == [*branches, None]
        assert [row.sequence for row in rows] == [1, 2, 3, 4]
        assert sum(row.amount_kopecks for row in rows) == 15_000


def test_cancelled_violation_requires_owner_linked_compensation(
    app, scenario, session_factory
):
    with session_factory.begin() as session:
        now = datetime.now(UTC)
        plan = WorkShift(
            organization_id=scenario.organization_id,
            branch_id=scenario.branch,
            employee_id=scenario.employee_id,
            starts_at=now - timedelta(minutes=10),
            ends_at=now + timedelta(hours=4),
        )
        session.add(plan)
        session.flush()
        plan_id = plan.id

    with TestClient(app) as master, TestClient(app) as admin, TestClient(app) as owner:
        login(master, scenario)
        login(admin, scenario, Role.ADMIN)
        login(owner, scenario, Role.OWNER)
        started = send(
            master,
            WORKDAYS + "/check-in",
            {
                "branch_id": str(scenario.branch),
                "request_id": str(uuid4()),
                "work_shift_id": str(plan_id),
            },
        )
        day = f"{WORKDAYS}/{started['id']}"
        review = day + "/violations/late/review"
        item = send(
            admin,
            review,
            {"decision": "confirm", "reason": "синтетическое подтверждение"},
        )
        (proposal,) = item["corrections"]
        assert proposal["amount_kopecks"] == 20_000 and proposal["status"] == "proposed"
        send(master, day + "/finish")
        workday_report(master, day, manual_edit(), "late-does-not-withhold")
        assert [row.amount_kopecks for row in entries(session_factory, scenario)] == [
            100_000
        ]

        adjustments = f"{FINANCE}/masters/{scenario.employee_id}/adjustments"
        request = {
            "key": "explicit-owner-adjustment",
            "reason": "отдельное подтверждённое решение",
            "amount_kopecks": -20_000,
            "violation_id": proposal["violation_id"],
        }
        send(admin, adjustments, request, status=403)
        original = send(owner, adjustments, request)
        assert original["amount_kopecks"] == -20_000
        send(
            owner,
            adjustments,
            {**request, "key": "duplicate-violation-charge"},
            status=409,
        )
        cancelled = send(
            admin, review, {"decision": "cancel", "reason": "ошибка времени"}
        )
        assert cancelled["corrections"][0]["status"] == "cancelled"
        assert [row.amount_kopecks for row in entries(session_factory, scenario)] == [
            100_000,
            -20_000,
        ]
        with session_factory() as session:
            pending = pending_violation_reversals(
                session,
                organization_id=scenario.organization_id,
                employee_id=scenario.employee_id,
            )
            assert [row.id for row in pending] == [UUID(original["id"])]

        reverse = f"{FINANCE}/operations/{original['id']}/reverse"
        fix = {"key": "revert-cancelled-adjustment", "reason": "нарушение отменено"}
        send(admin, reverse, fix, status=403)
        compensation = send(owner, reverse, fix)
        assert compensation["related_operation_id"] == original["id"]
        assert compensation["amount_kopecks"] == 20_000
        assert send(owner, reverse, fix) == compensation
        with session_factory() as session:
            assert (
                pending_violation_reversals(
                    session,
                    organization_id=scenario.organization_id,
                    employee_id=scenario.employee_id,
                )
                == []
            )
        assert [row.amount_kopecks for row in entries(session_factory, scenario)] == [
            100_000,
            -20_000,
            20_000,
        ]


def test_accrual_failure_rolls_back_report_confirmation(
    app, scenario, session_factory, monkeypatch
):
    with TestClient(app) as master:
        login(master, scenario)
        day = day_start(master, scenario)
        send(master, day + "/finish")
        edit = manual_edit()
        ready = send(master, day + "/report/preview", edit)
        request = report_payload(edit, ready, "roll-back-both-records")

        def unavailable(*args, **kwargs):
            raise APIError(503, "finance_temporarily_unavailable", "проверка отката")

        with monkeypatch.context() as patch:
            patch.setattr(accrual, "append_operation", unavailable)
            send(master, day + "/report/confirm", request, status=503)
        with session_factory() as session:
            assert (
                session.scalar(select(func.count()).select_from(WorkdayReportVersion))
                == 0
            )
        assert entries(session_factory, scenario) == []
        confirmed = send(master, day + "/report/confirm", request)
        assert confirmed["version"] == 1
        (entry,) = entries(session_factory, scenario)
        assert entry.amount_kopecks == 100_000
