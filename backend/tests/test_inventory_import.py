import json
from pathlib import Path

import pytest
from openpyxl import Workbook
from sqlalchemy import func, select

from barberopt.config import Settings
from barberopt.inventory import catalog_import
from barberopt.inventory.catalog_import import (
    CatalogError,
    apply_catalog,
    local_database_url,
    plan_workbook,
    save_plan,
)
from barberopt.inventory.models import (
    InventoryBalance,
    InventoryOperation,
    InventoryProduct,
)
from barberopt.organizations.models import Organization

HEADERS = {
    "B": "Категория",
    "C": "Бренд",
    "D": "Оригинальное название",
    "E": "Название на русском",
    "F": "Описание",
    "G": "Характеристики",
    "H": "Фасовка",
    "I": "Цена",
    "J": "Остаток",
    "K": "Комментарий",
    "L": "Артикул производителя",
    "M": "Ссылка на производителя",
    "Q": "Штрихкод EAN-13",
}


def source(path: Path, rows: list[dict[str, object]]) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Каталог"
    for column, heading in HEADERS.items():
        sheet[f"{column}7"] = heading
    for number, row in enumerate(rows, 8):
        for column, value in {"B": "Учебная категория", **row}.items():
            sheet[f"{column}{number}"] = value
        if row.get("M") == "ссылка":
            sheet[f"M{number}"].hyperlink = "https://example.test/items/demo"
    workbook.create_sheet("Услуги")["A1"] = "служебная запись"
    workbook.save(path)
    workbook.close()
    return path


def template(path: Path, plan, decisions: list[dict[str, object]]) -> Path:
    by_number = {row.row: row for row in plan.rows}
    data = {
        "version": 1,
        "source_sha256": plan.source_sha256,
        "rows": [
            {
                **decision,
                "fingerprint": by_number[decision["row"]].fingerprint,
            }
            for decision in decisions
        ],
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_prepares_units_and_identifiers_without_copying_finance_or_notes(tmp_path):
    workbook = source(
        tmp_path / "synthetic.xlsx",
        [
            {
                "C": "American Crew",
                "D": "Precision Blend Dark 2/3",
                "E": "Учебный краситель",
                "H": "3 × 40 мл",
                "I": 876543,
                "J": 987654,
                "K": "synthetic-private-note",
                "L": "DEMO-SKU",
                "M": "ссылка",
                "Q": "4006381333931",
            },
            {
                "C": "American Crew",
                "D": "Precision Blend Activator",
                "E": "Учебный активатор",
                "G": "Флакон с дозатором.",
                "H": "500 мл",
            },
            {"E": "Учебные перчатки размер M", "H": "коробка 100 шт."},
            {"E": "Учебные перчатки размер L", "H": "100 шт."},
        ],
    )
    plan = plan_workbook(workbook)
    assert plan.counts() == {"rows": 4, "ready": 0, "review": 4, "excluded": 0}
    dye, activator, gloves, unclear = plan.rows
    assert (
        dye.product.stock_unit,
        dye.product.purchase_unit,
        dye.product.purchase_factor,
    ) == ("туба", "коробка", 3)
    assert dye.product.packaging == "40 мл"
    assert dye.product.variant == "2/3"
    assert dye.product.barcode == "4006381333931"
    assert dye.product.manufacturer_url == "https://example.test/items/demo"
    assert activator.product.stock_unit == "флакон"
    assert activator.product.purchase_factor == 1
    assert gloves.product.stock_unit == "коробка"
    assert gloves.product.purchase_factor == 1
    assert gloves.product.variant == "M"
    assert unclear.product.variant == "L"
    assert "stock_unit_required" in unclear.review

    save_plan(plan, tmp_path / "private")
    saved = tmp_path / "private" / "prepared-catalog.json"
    assert (saved.stat().st_mode & 0o777) == 0o600
    checked = json.dumps(
        [row["product"] for row in json.loads(saved.read_text())["rows"]]
    )
    assert "synthetic-private-note" not in checked
    assert "служебная запись" not in checked
    assert "876543" not in checked and "987654" not in checked


def test_duplicate_candidates_and_mapping_are_bound_to_source_and_row(tmp_path):
    workbook = source(
        tmp_path / "synthetic.xlsx",
        [
            {"E": "Демо помада", "H": "банка 50 г"},
            {"E": "Демо помада", "H": "банка 100 г"},
            {"E": "  Демо  помада ", "H": "банка 50 г"},
        ],
    )
    first = plan_workbook(workbook)
    assert [row.duplicate_rows for row in first.rows] == [(10,), (), (8,)]
    approved = template(
        tmp_path / "reviewed.json",
        first,
        [
            {"row": 8, "purpose": "sale"},
            {"row": 9, "purpose": "sale"},
            {"row": 10, "exclude": True},
        ],
    )
    interpreted = plan_workbook(workbook, approved)
    assert [row.row for row in interpreted.ready] == [8, 9]
    broken = json.loads(approved.read_text())
    broken["rows"][0]["fingerprint"] = "a" * 64
    approved.write_text(json.dumps(broken))
    with pytest.raises(CatalogError, match="mapping_row_changed"):
        plan_workbook(workbook, approved)

    source(workbook, [{"E": "Другая строка", "H": "банка 50 г"}])
    with pytest.raises(CatalogError, match="mapping_source_changed"):
        plan_workbook(workbook, approved)


def test_formula_and_small_package_pieces_require_review(tmp_path):
    workbook = source(
        tmp_path / "synthetic.xlsx",
        [
            {"E": "=1+1", "H": "бутылка 50 мл"},
            {"E": "Учебные лезвия", "H": "коробка 100 шт."},
            {"E": "Стойка учебная", "H": "не подтверждено"},
        ],
    )
    plan = plan_workbook(workbook)
    assert "invalid_source_cell" in plan.rows[0].review
    assert "packaging_required" in plan.rows[2].review
    approved = template(
        tmp_path / "reviewed.json",
        plan,
        [{"row": 9, "purpose": "work", "stock_unit": "штука"}],
    )
    with pytest.raises(CatalogError, match="invalid_small_consumable_units"):
        plan_workbook(workbook, approved)


def test_merge_areas_count_toward_preflight_budget_before_loading(
    tmp_path, monkeypatch
):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Каталог"
    sheet.append(["Категория", "Название на русском", "Фасовка"])
    sheet.append(["Учебная категория", "Учебный товар", "1 шт"])
    other = workbook.create_sheet("Услуги")
    other.sheet_state = "hidden"
    other["A1"] = "служебная запись"
    other.merge_cells("A1:B2")
    path = tmp_path / "small-merge.xlsx"
    workbook.save(path)
    workbook.close()

    assert plan_workbook(path).counts()["rows"] == 1

    def unexpected_load(*_args, **_kwargs):
        pytest.fail("the worksheet budget should be checked before loading")

    # Seven written cells and a four-cell merge fit separately, but not together.
    monkeypatch.setattr(catalog_import, "MAX_WORKBOOK_CELLS", 9)
    monkeypatch.setattr(catalog_import, "load_workbook", unexpected_load)
    with pytest.raises(CatalogError, match="workbook_limits"):
        plan_workbook(path)


def test_corrupt_workbook_and_unsafe_output_fail_closed(tmp_path):
    corrupted = tmp_path / "broken.xlsx"
    corrupted.write_bytes(b"synthetic unreadable data")
    with pytest.raises(CatalogError, match="invalid_workbook"):
        plan_workbook(corrupted)
    normal = source(tmp_path / "synthetic.xlsx", [{"E": "Демо товар", "H": "1 шт"}])
    plan = plan_workbook(normal)
    tree = tmp_path / "tracked"
    tree.mkdir()
    (tree / ".git").touch()
    with pytest.raises(CatalogError, match="unsafe_output_directory"):
        save_plan(plan, tree / "expected-private")


@pytest.mark.parametrize(
    ("environment", "url"),
    [
        ("production", "postgresql+psycopg://127.0.0.1/barberopt_test"),
        ("production", "postgresql+psycopg://127.0.0.1/barberopt"),
        ("local", "postgresql+psycopg://127.0.0.1/other_local"),
        ("local", "postgresql+psycopg://database.invalid/barberopt_test"),
        (
            "local",
            "postgresql+psycopg://127.0.0.1/barberopt_test?host=database.invalid",
        ),
    ],
)
def test_catalog_writes_require_explicit_local_target(environment, url):
    with pytest.raises(CatalogError, match="dedicated_local_database_required"):
        local_database_url(Settings(environment=environment, database_url=url))


def test_catalog_accepts_default_local_postgres_database():
    url = "postgresql+psycopg://127.0.0.1/barberopt"
    assert local_database_url(Settings(environment="local", database_url=url)) == url


def test_import_twice_preserves_identity_and_creates_no_stock(
    tmp_path, session_factory
):
    workbook = source(
        tmp_path / "synthetic.xlsx",
        [
            {"E": "Демо товар", "H": "банка 50 г", "M": "ссылка"},
            {"E": "Демо товар", "H": "банка 100 г"},
        ],
    )
    plan = plan_workbook(workbook)
    approved = template(
        tmp_path / "reviewed.json",
        plan,
        [{"row": 8, "purpose": "sale"}, {"row": 9, "purpose": "sale"}],
    )
    admitted = plan_workbook(workbook, approved)
    with session_factory.begin() as session:
        org = Organization(slug="catalog-test", name="Демо организации")
        session.add(org)
        session.flush()
        organization_id = org.id
        assert apply_catalog(
            session, organization_id=organization_id, rows=admitted.rows
        ) == {"created": 2, "unchanged": 0, "database_review": 0}

    with session_factory.begin() as session:
        before = set(session.scalars(select(InventoryProduct.id)))
        assert apply_catalog(
            session, organization_id=organization_id, rows=admitted.rows
        ) == {"created": 0, "unchanged": 2, "database_review": 0}
        assert set(session.scalars(select(InventoryProduct.id))) == before
        for model in (InventoryBalance, InventoryOperation):
            assert session.scalar(select(func.count()).select_from(model)) == 0


def test_missing_variant_is_a_duplicate_candidate_without_confusing_distinct_variants(
    tmp_path,
):
    workbook = source(
        tmp_path / "synthetic.xlsx",
        [
            {"E": "Учебный краситель", "H": "туба 40 мл", "G": "Оттенок 4/5"},
            {"E": "Учебный краситель", "H": "туба 40 мл", "G": "Оттенок 2/3"},
            {"E": "Учебный краситель", "H": "туба 40 мл"},
        ],
    )
    plan = plan_workbook(workbook)
    assert [row.duplicate_rows for row in plan.rows] == [(10,), (10,), (8, 9)]
