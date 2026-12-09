"""Reproducible workday scenarios through the existing FastAPI app and PostgreSQL."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_camouflage_procedures import HEADERS, OTHER_MASTER, login
from test_camouflage_procedures import app as app  # noqa: PLC0414 (pytest fixture)
from test_camouflage_procedures import scenario as scenario  # noqa: PLC0414 (pytest fixture)

from barberopt.auth.models import Account, Role
from barberopt.inventory.camouflage_stock_models import (
    CamouflagePackage,
    CamouflageVolumeEvent,
)
from barberopt.inventory.ledger import OpeningAmount, post_opening
from barberopt.inventory.models import (
    InventoryBalance,
    InventoryMovement,
    InventoryOperation,
    InventoryProduct,
)
from barberopt.scheduling.workday_inventory_models import (
    WorkdayCamouflageLink,
    WorkdaySaleLink,
)
from barberopt.scheduling.workday_models import Workday

INVENTORY = "/api/v1/inventory"
WORKDAYS = "/api/v1/workdays"


@dataclass(frozen=True)
class Retail:
    first: UUID
    second: UUID
    shortage: UUID


@pytest.fixture
def retail(session_factory, scenario):
    with session_factory.begin() as session:
        category = session.get(InventoryProduct, scenario.dye60).category_id
        owner = session.scalar(
            select(Account).where(
                Account.organization_id == scenario.organization_id,
                Account.role == Role.OWNER,
            )
        )
        products = [
            InventoryProduct(
                organization_id=scenario.organization_id,
                category_id=category,
                name=name,
                stock_unit="штука",
                purpose="sale",
                retail_price_kopecks=amount,
                retail_price_updated_at=datetime.now(UTC)
                if amount is not None
                else None,
            )
            for name, amount in (
                ("синтетическая помада", 60_000),
                ("синтетический шампунь", 40_000),
                ("синтетическая паста", None),
            )
        ]
        session.add_all(products)
        session.flush()
        post_opening(
            session,
            owner,
            key="workday-test-retail",
            reason="синтетическая инвентаризация",
            amounts=[
                OpeningAmount(scenario.closed, product.id, quantity)
                for product, quantity in zip(products, (5, 5, 0), strict=True)
            ],
        )
        return Retail(*(product.id for product in products))


def send(client, path, body=None, *, status=200):
    response = client.post(path, headers=HEADERS, json=body)
    assert response.status_code == status, response.json()
    return response.json()


def day_start(client, scenario):
    result = send(
        client,
        WORKDAYS + "/check-in",
        {
            "branch_id": str(scenario.branch),
            "request_id": str(uuid4()),
        },
    )
    return f"{WORKDAYS}/{result['id']}"


def sale(branch, product, amount):
    return {
        "kind": "sale",
        "branch_id": str(branch),
        "product_id": str(product),
        "quantity": 1,
        "actual_sale_total_kopecks": amount,
    }


def stock_sale(client, payload, key):
    ready = send(client, INVENTORY + "/operations/preview", payload)
    command = {
        "operation": payload,
        "key": key,
        "preview_token": ready["preview_token"],
    }
    return send(client, INVENTORY + "/operations", command), command


def workday_sale(client, day, payload, key):
    draft = {"sale": payload}
    ready = send(client, day + "/sales/preview", draft)
    command = {**draft, "key": key, "preview_token": ready["preview_token"]}
    return send(client, day + "/sales", command), command


def camouflage(scenario, *, opening=True):
    return {
        "occurrence_id": str(uuid4()),
        "branch_id": str(scenario.branch),
        "occurred_at": datetime.now(UTC).isoformat(),
        "system": "kondor",
        "procedure_kind": "beard",
        "dye_product_id": str(scenario.dye60),
        "developer_product_id": str(scenario.developer_kondor),
        "service_price_kopecks": 100_000,
        "opening": {"dye_packages": int(opening), "developer_packages": int(opening)},
    }


def report_payload(edit, prepared, key, *, reason=None):
    return {
        "key": key,
        "actually_confirmed": True,
        "edit": edit,
        "preview_token": prepared["preview_token"],
        "reason": reason,
    }


def stock(client, day):
    response = client.get(day + "/stock")
    assert response.status_code == 200, response.json()
    return response.json()


def test_full_workday_1880_and_no_repeat_stock(app, scenario, retail, session_factory):
    with TestClient(app) as client:
        login(client, scenario)
        day = day_start(client, scenario)
        first_sale = sale(scenario.branch, retail.first, 60_000)
        native, original = stock_sale(client, first_sale, "workday-sale-during-shift")
        assert native["suggested_unit_price_kopecks"] == 60_000
        procedure = camouflage(scenario)
        path = INVENTORY + "/camouflage/procedures"
        prepared = send(client, path + "/preview", procedure)
        command = {
            "procedure": procedure,
            "actually_performed": True,
            "physical_receipt_confirmed": True,
            "preview_token": prepared["preview_token"],
        }
        confirmed = send(client, path + "/confirm", command)
        assert confirmed["reward"]["reward_kopecks"] == 31_500
        send(client, day + "/finish")

        clients = [str(uuid4()), str(uuid4())]
        edit = {
            "tips_kopecks": 25_000,
            "services_complete": True,
            "manual_services": [
                {
                    "occurrence_id": str(uuid4()),
                    "client_id": client_id,
                    "name": name,
                    "category": "haircut",
                    "quantity": 1,
                    "gross_kopecks": gross,
                }
                for client_id, name, gross in zip(
                    clients,
                    ("короткая стрижка", "стрижка ножницами"),
                    (120_000, 150_000),
                    strict=True,
                )
            ],
            "camouflage_details": [
                {"procedure_id": confirmed["id"], "client_id": clients[0]}
            ],
        }
        draft_before = send(client, day + "/report/preview", edit)
        missed, replay = workday_sale(
            client,
            day,
            sale(scenario.branch, retail.second, 40_000),
            "workday-sale-missed",
        )
        assert missed["gross_kopecks"] == 40_000
        assert missed["occurred_at"] is None
        stale = send(
            client,
            day + "/report/confirm",
            report_payload(edit, draft_before, "workday-closed"),
            status=409,
        )
        assert "stale" in stale["error"]["code"]

        prepared = send(client, day + "/report/preview", edit)
        final_request = report_payload(edit, prepared, "workday-closed")
        final = send(client, day + "/report/confirm", final_request)
        assert final["state"] == "complete", final
        totals = final["snapshot"]["totals"]
        assert totals["ordinary_reward_kopecks"] == 121_500
        assert totals["camouflage_reward_kopecks"] == 31_500
        assert totals["sales_reward_kopecks"] == 10_000
        assert totals["tips_kopecks"] == 25_000
        assert totals["earnings_kopecks"] == 188_000
        assert totals["barbershop_share_before_expenses_kopecks"] == 307_000
        assert send(client, day + "/report/confirm", final_request) == final
        assert send(client, day + "/sales", replay) == missed
        assert send(client, INVENTORY + "/operations", original) == native
        assert send(client, path + "/confirm", command)["id"] == confirmed["id"]
        assert (
            send(
                client,
                day + "/sales/preview",
                {"sale": sale(scenario.branch, retail.second, 40_000)},
                status=409,
            )["error"]["code"]
            == "workday_report_immutable"
        )
        snapshot = stock(client, day)
        assert {item["id"] for item in snapshot["sales"]} == {
            native["id"],
            missed["id"],
        }
        assert [item["id"] for item in snapshot["camouflages"]] == [confirmed["id"]]
        assert (
            snapshot["sale_candidates"] == []
            and snapshot["camouflage_candidates"] == []
        )

    with session_factory.begin() as session:
        products = (
            retail.first,
            retail.second,
            scenario.dye60,
            scenario.developer_kondor,
        )
        closed = {
            row.product_id: row.quantity
            for row in session.scalars(
                select(InventoryBalance).where(
                    InventoryBalance.organization_id == scenario.organization_id,
                    InventoryBalance.location_id == scenario.closed,
                    InventoryBalance.product_id.in_(products),
                )
            )
        }
        assert closed[retail.first] == closed[retail.second] == 4
        assert closed[scenario.dye60] == closed[scenario.developer_kondor] == 4
        remaining = {
            row.product_id: row.remaining_ml
            for row in session.scalars(select(CamouflagePackage))
        }
        assert remaining == {scenario.dye60: 45, scenario.developer_kondor: 485}
        sales = session.scalars(
            select(InventoryMovement).where(InventoryMovement.part == "sale")
        )
        assert {
            (row.product_id, row.quantity_before, row.quantity_after) for row in sales
        } == {
            (retail.first, 5, 4),
            (retail.second, 5, 4),
        }
        spent = session.scalars(
            select(CamouflageVolumeEvent.delta_ml).where(
                CamouflageVolumeEvent.action == "procedure"
            )
        ).all()
        assert spent == [-15, -15]
        for product in (scenario.dye60, scenario.developer_kondor):
            common = session.get(
                InventoryBalance,
                (
                    scenario.organization_id,
                    scenario.branch,
                    scenario.common,
                    product,
                ),
            )
            assert common.quantity == 1
        assert session.scalar(select(func.count()).select_from(WorkdaySaleLink)) == 2
        assert (
            session.scalar(select(func.count()).select_from(WorkdayCamouflageLink)) == 1
        )


def test_review_supplements_and_shortage_resolution_keep_financial_history(
    app, scenario, retail, session_factory
):
    with TestClient(app) as client:
        login(client, scenario)
        day = day_start(client, scenario)
        proposed = {"sale": sale(scenario.branch, retail.shortage, None)}
        assert send(client, day + "/sales/preview", proposed, status=409)["error"][
            "code"
        ] == ("inventory_insufficient_stock")
        report_shortage = {**proposed, "key": "understocked-sale-fact"}
        pending = send(client, day + "/sales/shortages", report_shortage)
        assert pending["status"] == "reconciliation_required"
        assert pending["operation_id"] is None and pending["gross_kopecks"] is None
        assert send(client, day + "/sales/shortages", report_shortage) == pending
        missed_camouflage = camouflage(scenario, opening=False)
        send(client, day + "/finish")

        preliminary_edit = {"services_complete": False, "tips_kopecks": None}
        preview = send(client, day + "/report/preview", preliminary_edit)
        first = send(
            client,
            day + "/report/confirm",
            report_payload(preliminary_edit, preview, "needs-review"),
        )
        assert first["state"] == "review_required"
        assert first["snapshot"]["totals"]["earnings_kopecks"] is None

        missed, _ = workday_sale(
            client, day, sale(scenario.branch, retail.second, 40_000), "supplement-sale"
        )
        camo_preview = send(client, day + "/camouflage/preview", missed_camouflage)
        assert camo_preview["can_post"] is False
        camo = send(
            client,
            day + "/camouflage",
            {
                "procedure": missed_camouflage,
                "preview_token": camo_preview["preview_token"],
                "actually_performed": True,
            },
        )
        assert camo["status"] == "reconciliation_required"
        assert camo["reward"]["reward_kopecks"] == 31_500
        edit = {
            "base_version": first["version"],
            "services_complete": True,
            "tips_kopecks": 0,
            "sale_amounts": [{"sale_id": pending["id"], "gross_kopecks": 70_000}],
            "camouflage_details": [
                {"procedure_id": camo["id"], "client_id": str(uuid4())}
            ],
        }
        prepared = send(client, day + "/report/preview", edit)
        completed = send(
            client,
            day + "/report/confirm",
            report_payload(
                edit,
                prepared,
                "review-resolved",
                reason="добавлены подтверждённые факты",
            ),
        )
        assert completed["state"] == "complete", completed
        assert completed["snapshot"]["stock_reconciliation_required"]
        assert completed["snapshot"]["totals"]["earnings_kopecks"] == 42_500
        assert (
            send(
                client,
                day + "/sales/shortages",
                {
                    **report_shortage,
                    "key": "new-closed-fact",
                },
                status=409,
            )["error"]["code"]
            == "workday_report_immutable"
        )

        with session_factory.begin() as session:
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(InventoryMovement)
                    .where(
                        InventoryMovement.product_id == retail.shortage,
                        InventoryMovement.part == "sale",
                    )
                )
                == 0
            )

        login(client, scenario, role=Role.OWNER)
        receipt = {
            "kind": "receipt",
            "branch_id": str(scenario.branch),
            "lines": [
                {"product_id": str(retail.shortage), "quantity": 1, "unit": "штука"},
            ],
        }
        receipt_preview = send(client, INVENTORY + "/operations/preview", receipt)
        send(
            client,
            INVENTORY + "/operations",
            {
                "operation": receipt,
                "key": "synth-stock-recovery",
                "preview_token": receipt_preview["preview_token"],
            },
        )

        login(client, scenario)
        native_preview = send(
            client, INVENTORY + "/operations/preview", proposed["sale"]
        )
        native_replay = send(
            client,
            INVENTORY + "/operations",
            {
                "operation": proposed["sale"],
                "key": report_shortage["key"],
                "preview_token": native_preview["preview_token"],
            },
            status=409,
        )
        assert native_replay["error"]["code"] == "inventory_idempotency_conflict"
        resolution = f"{day}/sales/shortages/{pending['id']}"
        ready = send(client, resolution + "/preview")
        reconcile = {
            "key": "resolve-existing-sale",
            "preview_token": ready["preview_token"],
        }
        resolved = send(client, resolution + "/resolve", reconcile)
        assert resolved["id"] == pending["id"] and resolved["operation_id"] is not None
        assert resolved["status"] == "posted" and resolved["gross_kopecks"] is None
        assert send(client, resolution + "/resolve", reconcile) == resolved
        assert {item["id"] for item in stock(client, day)["sales"]} == {
            pending["id"],
            missed["id"],
        }
        latest = client.get(day + "/report")
        assert latest.status_code == 200
        assert latest.json()["latest"] == completed

    with session_factory.begin() as session:
        closed = session.get(
            InventoryBalance,
            (
                scenario.organization_id,
                scenario.branch,
                scenario.closed,
                retail.shortage,
            ),
        )
        assert closed.quantity == 0
        row = session.get(InventoryOperation, UUID(resolved["operation_id"]))
        assert row.actual_sale_total_kopecks is None
        movements = session.scalars(
            select(InventoryMovement).where(
                InventoryMovement.product_id == retail.shortage,
                InventoryMovement.part == "sale",
            )
        ).all()
        assert len(movements) == 1


def test_attach_only_a_scoped_historical_sale_and_keep_one_shift(
    app, scenario, retail, session_factory
):
    with TestClient(app) as client:
        login(client, scenario)
        earlier, _ = stock_sale(
            client, sale(scenario.branch, retail.first, 60_000), "historical-sale"
        )
        sale_time = datetime.fromisoformat(earlier["occurred_at"])
        with session_factory.begin() as session:
            master = session.scalar(
                select(Account).where(
                    Account.organization_id == scenario.organization_id,
                    Account.employee_id == scenario.employee_id,
                )
            )
            days = [
                Workday(
                    organization_id=scenario.organization_id,
                    branch_id=scenario.branch,
                    employee_id=scenario.employee_id,
                    checked_in_by_account_id=master.id,
                    checked_in_at=sale_time - timedelta(minutes=delta),
                    ended_at=sale_time + timedelta(microseconds=1),
                )
                for delta in (5, 10)
            ]
            session.add_all(days)
            session.flush()
            first, second = [f"{WORKDAYS}/{day.id}" for day in days]

        assert stock(client, first)["sales"] == []
        assert stock(client, second)["sales"] == []
        assert [item["id"] for item in stock(client, first)["sale_candidates"]] == [
            earlier["id"]
        ]
        assert [item["id"] for item in stock(client, second)["sale_candidates"]] == [
            earlier["id"]
        ]

        path = f"/sales/{earlier['id']}"
        linked = client.put(first + path, headers=HEADERS)
        assert linked.status_code == 200, linked.json()
        assert linked.json()["source"] == "attached"
        assert client.put(first + path, headers=HEADERS).json() == linked.json()
        conflict = client.put(second + path, headers=HEADERS)
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "workday_sale_linked"
        assert stock(client, second)["sale_candidates"] == []

        outside, _ = stock_sale(
            client, sale(scenario.branch, retail.second, None), "outside-sale"
        )
        assert outside["actual_sale_total_kopecks"] is None
        wrong = client.put(first + f"/sales/{outside['id']}", headers=HEADERS)
        assert (
            wrong.status_code == 422
            and wrong.json()["error"]["code"] == "workday_inventory_time"
        )
        login(client, scenario, email=OTHER_MASTER)
        assert client.get(first + "/stock").status_code == 404
        assert client.put(first + path, headers=HEADERS).status_code == 404
        login(client, scenario, role=Role.OWNER)
        assert client.get(first + "/stock").status_code == 200
        assert client.put(first + path, headers=HEADERS).status_code == 403
