"""Prepare and, when explicitly requested, apply a local inventory catalogue."""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal, localcontext
from io import BytesIO
from itertools import combinations
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring, iterparse
from openpyxl import load_workbook
from openpyxl.packaging.manifest import Manifest
from openpyxl.reader.excel import _find_workbook_part
from openpyxl.reader.workbook import WorkbookParser
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.cell_range import CellRange
from openpyxl.xml.constants import ARC_CONTENT_TYPES, SHEET_MAIN_NS
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from barberopt.config import Settings
from barberopt.db import create_database_engine
from barberopt.errors import APIError
from barberopt.inventory.catalog_schemas import (
    CAMOUFLAGE_FIELDS,
    CATALOG_SOURCE_ATTRIBUTE,
    CamouflageComponent,
    CamouflageSystem,
    ProductCreate,
    Purpose,
)
from barberopt.inventory.models import MAX_RETAIL_PRICE_KOPECKS, normalize_label
from barberopt.organizations.models import Organization

MAX_SOURCE_BYTES = 8 * 1024 * 1024
MAX_EXPANDED_BYTES = 32 * 1024 * 1024
MAX_MAPPING_BYTES = 1024 * 1024
MAX_ARCHIVE_MEMBERS = 512
MAX_WORKBOOK_CELLS = 150_000
MAX_HEADER_ROWS = 24
MAX_ROWS = 2048
MAX_COLUMNS = 64
MAX_DUPLICATE_EXAMPLES = 8
CATALOG_SHEET = "Каталог"
SCHEMA_VERSION = 2

HEADERS = {
    "категория": "category",
    "бренд": "brand",
    "оригинальное название": "original_name",
    "название на русском": "name",
    "описание": "description",
    "характеристики": "specs",
    "фасовка": "packaging",
    "цена, ₽": "retail_price",
    "артикул производителя": "manufacturer_sku",
    "ссылка на производителя": "manufacturer_url",
    "штрихкод ean-13": "barcode",
}
REQUIRED_HEADERS = {"category", "name", "packaging"}
UNCONFIRMED_TEXT = re.compile(
    r"^(?:[-–—]+|нет(?: данных)?|н/?д|не (?:найден\w*|указан\w*|установлен\w*|подтвержд\w*)"
    r"|(?:требуется\s+)?уточн\w*|unknown)(?:[.!])?$",
    re.IGNORECASE,
)
PRIVATE_TEXT = re.compile(
    r"(?:https?://|[@₽$€]|(?<!\d)(?:\+?\d[\s().-]*){10,11}(?!\d)|"
    r"\b(?:руб(?:лей)?|RUB|USD|EUR)\b|"
    r"\b(?:пароль|password|token|секрет|email|телефон|стоимость|цена)\s*[:=])",
    re.IGNORECASE,
)
PACK_UNITS = {
    "коробка": r"\b(?:короб(?:ка|ке|ки|ку|ок)|box)\b",
    "пачка": r"\b(?:пач(?:ка|ке|ки|ку|ек)|pack)\b",
    "упаковка": r"\b(?:упаков(?:ка|ке|ки|ку|ок)|пакет(?:е|ик|а)?|саше|package|pouch)\b",
    "флакон": r"\b(?:флакон(?:а|е|ов|ы)?|бутыл(?:ка|ке|ки|ку|ок)|bottle)\b",
    "банка": r"\b(?:банк(?:а|е|и|у|ок)|баночк(?:а|е|и|у)|jar)\b",
    "туба": r"\b(?:туб(?:а|е|у|ы)?|тюбик(?:а|е|ов|и)?|tube)\b",
    "канистра": r"\bканистр(?:а|е|у|ы)?\b",
    "баллон": r"\b(?:баллон(?:а|е|ов|ы)?|аэрозоль|aerosol)\b",
    "рулон": r"\bрулон(?:а|е|ов|ы)?\b",
    "штука": r"(?<!\d)1\s*(?:шт\.?|piece|pc)(?!\w)",
}
SPEC_UNITS = re.compile(
    r"(?:^|[.;])\s*(?:форма выпуска|тип упаковки|тара|формат)\s*[:—-]\s*([^.;]{1,60})",
    re.IGNORECASE,
)
SPEC_PHRASE_UNITS = re.compile(
    r"(?:^|[.;])\s*(флакон|бутылка|банка|туба|тюбик|канистра|баллон|рулон|пачка|коробка)\b",
    re.IGNORECASE,
)
SMALL_CONSUMABLE = re.compile(
    r"лезви|перчат|салфет|размешив|ватн(?:ые|ых) (?:палоч|диск)|"
    r"воротнич|одноразов\w+ (?:стакан|полотен|простын)",
    re.IGNORECASE,
)
MULTIPACK_COUNT = re.compile(r"^\d{1,5}\s*(?:шт\.?|pcs\.?|pieces)(?!\w)", re.IGNORECASE)
SHADE_CODE = re.compile(r"(?<!\d)(\d{1,2})\s*/\s*(\d{1,2})(?!\d)")
SHADE_LABEL = re.compile(
    r"(?:оттенок|тон|shade)\s*[:№#]?\s*([0-9]{1,2}\s*/\s*[0-9]{1,2})",
    re.IGNORECASE,
)
SIZE = re.compile(
    r"(?:размер|р-р|size)\s*[:№#]?\s*(XXS|XS|S|M|L|XL|XXL|XXXL)\b",
    re.IGNORECASE,
)
THREE_TUBES = re.compile(
    r"^3\s*(?:[xх×*]\s*|тубы?\s*(?:по|[xх×*])\s*)"
    r"(\d+(?:[.,]\d+)?\s*(?:мл|ml|г|g))\s*\.?$",
    re.IGNORECASE,
)
VOLUME_ML = re.compile(r"(?<![\d.,])(\d{1,6})\s*(?:мл|ml)\b", re.IGNORECASE)
MASS_PACK = re.compile(r"^\d+(?:[.,]\d+)?\s*(?:г|g|гр|кг|kg)\.?$", re.IGNORECASE)
LIQUID_PACK = re.compile(
    r"\d+(?:[.,]\d+)?\s*(?:мл|ml|л|l)\.?(?:\s*\([\d.,]+\s*%\))?",
    re.IGNORECASE,
)
DEVELOPER = re.compile(
    r"developer|оксид|окисл|эмульси|проявител|активатор|activat", re.IGNORECASE
)
COLORANT = re.compile(
    r"красител|колорант|краск|cream colo[u]?r|\bpigment\b", re.IGNORECASE
)
TOOLS_CARE = re.compile(
    r"машинк|триммер|clipper|ножев\w+ блок|инструмент|(?:дезинф|стерилиз)\w+",
    re.IGNORECASE,
)
KONDOR_SHADE = re.compile(
    r"(?:№\s*|\bno\.?\s*|#\s*|(?:оттенок|тон|shade)\s*[:№#]?\s*|"
    r"fast\s+shade\s+[-–—]?\s*)([2-7])\b",
    re.IGNORECASE,
)
COLOR_VARIANT = re.compile(
    r"\b(?:зел[её]н(?:ый|ая|ое)|син(?:ий|яя|ее)|красн(?:ый|ая|ое)|"
    r"ч[её]рн(?:ый|ая|ое)|бел(?:ый|ая|ое))\b",
    re.IGNORECASE,
)
INTERNAL_CATEGORY = re.compile(
    r"окраш|колорист|камуфл|дезинф|стерилиз|санитар|депиляц|эпиляц|"
    r"однораз|расход|хозяй|уборк|гост|текстил|лезви|кофе|уход за инструмент",
    re.IGNORECASE,
)
COSMETICS_CATEGORY = re.compile(
    r"волос|бород|брить|кож[аи]|лиц|стайлинг|укладк|косметик|парфюм",
    re.IGNORECASE,
)
PROFESSIONAL_USE = re.compile(
    r"для (?:профессионального (?:использования|применения)|работы (?:в|мастер)|"
    r"использования в (?:салоне|барбершопе))|\bв работе\b|\bprofessional use\b",
    re.IGNORECASE,
)
BOTTLED_COSMETIC = re.compile(
    r"шампун|shampoo|кондиционер|conditioner|одеколон|cologne|"
    r"лосьон|lotion|тоник|tonic|туалетн\w+ вод|парфюм|perfume|"
    r"масло для бороды|beard oil",
    re.IGNORECASE,
)
JAR_COSMETIC = re.compile(
    r"помад|pomade|глин|clay|воск для волос|hair wax", re.IGNORECASE
)
TOWEL = re.compile(r"полотенц[еа]|\btowel\b", re.IGNORECASE)
EXCEL_DECIMAL = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d{1,3})?")


class CatalogError(Exception):
    """Report a finite error code without workbook or connection data."""


class RowDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    row: int = Field(ge=1, le=MAX_ROWS)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    exclude: bool = False
    purpose: Purpose | None = None
    stock_unit: str | None = Field(default=None, max_length=40)
    packaging: str | None = Field(default=None, max_length=120)
    variant: str | None = Field(default=None, max_length=160)
    purchase_unit: str | None = Field(default=None, max_length=40)
    purchase_factor: int | None = Field(default=None, ge=1, le=1_000_000)


class MappingFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1]
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    rows: list[RowDecision] = Field(max_length=MAX_ROWS)


@dataclass(frozen=True, slots=True)
class ProductData:
    category: str | None
    name: str | None
    original_name: str | None = None
    brand: str | None = None
    packaging: str | None = None
    variant: str | None = None
    stock_unit: str | None = None
    purpose: Purpose | None = None
    purchase_unit: str | None = None
    purchase_factor: int = 1
    manufacturer_sku: str | None = None
    barcode: str | None = None
    manufacturer_url: str | None = None
    description: str | None = None
    attributes: dict[str, str] = field(default_factory=dict)
    retail_price_kopecks: int | None = None
    camouflage_system: CamouflageSystem | None = None
    camouflage_component: CamouflageComponent | None = None
    container_capacity_ml: int | None = None


@dataclass(frozen=True, slots=True)
class CatalogRow:
    row: int
    fingerprint: str
    product: ProductData
    review: tuple[str, ...]
    warnings: tuple[str, ...]
    duplicate_rows: tuple[int, ...] = ()
    excluded: bool = False
    retail_price_cell: str | None = None
    stock_unit_basis: str | None = None
    purpose_basis: str | None = None
    suggested_purpose: Purpose | None = None

    @property
    def ready(self) -> bool:
        return not self.excluded and not self.review and not self.duplicate_rows


@dataclass(frozen=True, slots=True)
class CatalogPlan:
    source_sha256: str
    rows: tuple[CatalogRow, ...]

    @property
    def ready(self) -> tuple[CatalogRow, ...]:
        return tuple(row for row in self.rows if row.ready)

    def counts(self) -> dict[str, int]:
        ready = len(self.ready)
        excluded = sum(row.excluded for row in self.rows)
        return {
            "rows": len(self.rows),
            "ready": ready,
            "review": len(self.rows) - ready - excluded,
            "excluded": excluded,
        }

    def price_counts(self) -> dict[str, int]:
        return {
            "prices_prepared": sum(
                row.product.retail_price_kopecks is not None for row in self.rows
            ),
            "prices_ready": sum(
                row.product.retail_price_kopecks is not None for row in self.ready
            ),
        }


class PreparedRow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    row: int = Field(ge=1, le=MAX_ROWS)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    status: Literal["ready", "review", "excluded"]
    product: ProductData
    retail_price_cell: str | None = Field(
        default=None, pattern=r"^[A-Z]{1,2}[1-9]\d{0,3}$"
    )
    stock_unit_basis: str | None = Field(default=None, max_length=64)
    purpose_basis: str | None = Field(default=None, max_length=64)


class PreparedCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[2]
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    rows: list[PreparedRow] = Field(min_length=1, max_length=MAX_ROWS)


def _label(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _clean(value: object, *, limit: int) -> str | None:
    if not isinstance(value, str) or len(value) > limit * 4:
        return None
    cleaned = " ".join(unicodedata.normalize("NFKC", value).split())
    if (
        not cleaned
        or len(cleaned) > limit
        or cleaned.startswith(("=", "@"))
        or any(unicodedata.category(char).startswith("C") for char in cleaned)
        or UNCONFIRMED_TEXT.fullmatch(cleaned)
        or PRIVATE_TEXT.search(cleaned)
    ):
        return None
    return cleaned


def _sku(value: object) -> str | None:
    candidate = _clean(str(value) if type(value) is int else value, limit=80)
    if candidate and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./_-]{0,79}", candidate):
        return candidate
    return None


def _barcode(value: object) -> str | None:
    candidate = str(value).strip() if type(value) in {int, str} else ""
    if not re.fullmatch(r"[0-9]{13}", candidate):
        return None
    weight = sum(
        int(digit) * (1 if position % 2 == 0 else 3)
        for position, digit in enumerate(candidate)
    )
    return candidate if weight % 10 == 0 else None


def _url(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 400:
        return None
    try:
        candidate = value.strip()
        parts = urlsplit(candidate)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or "." not in parts.hostname
            or parts.netloc != parts.hostname
            or parts.query
            or parts.fragment
            or PRIVATE_TEXT.search(parts.path)
            or any(
                char.isspace() or unicodedata.category(char).startswith("C")
                for char in candidate
            )
        ):
            return None
    except ValueError:
        return None
    return candidate


def _read_bytes(path: Path, limit: int, code: str) -> bytes:
    if not path.is_file():
        raise CatalogError(code)
    try:
        with path.open("rb") as source:
            data = source.read(limit + 1)
    except OSError:
        raise CatalogError(code) from None
    if not data or len(data) > limit:
        raise CatalogError(code)
    return data


def _check_archive(data: bytes) -> str:
    try:
        with ZipFile(BytesIO(data)) as archive:
            members = archive.infolist()
            if (
                len(members) > MAX_ARCHIVE_MEMBERS
                or len({member.filename for member in members}) != len(members)
                or sum(member.file_size for member in members) > MAX_EXPANDED_BYTES
                or any(member.flag_bits & 1 for member in members)
            ):
                raise CatalogError("workbook_limits")
            package = Manifest.from_tree(fromstring(archive.read(ARC_CONTENT_TYPES)))
            workbook_part = _find_workbook_part(package).PartName[1:]
            workbook = WorkbookParser(archive, workbook_part, keep_links=False)
            workbook.parse()
            if len(workbook.sheets) > MAX_ARCHIVE_MEMBERS:
                raise CatalogError("workbook_limits")
            # Match the worksheet parts the loader will parse, including hidden sheets.
            names = set(archive.namelist())
            targets = []
            catalog_target = None
            for sheet in workbook.sheets:
                if sheet.id:
                    relationship = workbook.rels[sheet.id]
                    if (
                        "chartsheet" not in relationship.Type
                        and relationship.target in names
                    ):
                        targets.append(relationship.target)
                        if sheet.name == CATALOG_SHEET:
                            catalog_target = relationship.target

            cells = 0
            for target in targets:
                with archive.open(target) as content:
                    for _, node in iterparse(content, events=("end",)):
                        if node.tag.endswith("}c"):
                            cells += 1
                        elif node.tag.endswith("}mergeCell"):
                            reference = node.get("ref", "")
                            if not reference or len(reference) > 32 or "!" in reference:
                                raise CatalogError("invalid_workbook")
                            merged = CellRange(reference)
                            cells += merged.size["rows"] * merged.size["columns"]
                        if cells > MAX_WORKBOOK_CELLS:
                            raise CatalogError("workbook_limits")
                        node.clear()
            if catalog_target is None:
                raise CatalogError("missing_catalog_sheet")
            return catalog_target
    except CatalogError:
        raise
    except Exception:  # noqa: BLE001
        raise CatalogError("invalid_workbook") from None


def _header(columns) -> dict[str, int] | None:
    matches = [
        (HEADERS.get(_label(cell.value)), index)
        for index, cell in enumerate(columns)
        if cell.data_type in {"s", "inlineStr"} and isinstance(cell.value, str)
    ]
    identified = [(name, index) for name, index in matches if name is not None]
    mapped = dict(identified)
    if not REQUIRED_HEADERS <= mapped.keys():
        return None
    if len(identified) != len(mapped):
        raise CatalogError("duplicate_catalog_headers")
    return mapped


def _price_literals(data: bytes, member: str, column: str) -> dict[str, int | None]:
    coordinates = re.compile(rf"{column}[1-9]\d{{0,3}}")
    cell_tag = f"{{{SHEET_MAIN_NS}}}c"
    value_tag = f"{{{SHEET_MAIN_NS}}}v"
    formula_tag = f"{{{SHEET_MAIN_NS}}}f"
    result = {}
    with ZipFile(BytesIO(data)) as archive, archive.open(member) as content:
        for _, node in iterparse(content, events=("end",)):
            if node.tag != cell_tag:
                continue
            coordinate = node.get("r", "")
            if coordinates.fullmatch(coordinate) and node.get("t", "n") == "n":
                value = node.findtext(value_tag)
                if value is not None and node.find(formula_tag) is None:
                    result[coordinate] = _price_kopecks(value)
            node.clear()
    return result


def _price_kopecks(value: str) -> int | None:
    if len(value) > 48 or not EXCEL_DECIMAL.fullmatch(value):
        return None
    with localcontext(prec=64):
        kopecks = Decimal(value).scaleb(2)
        if (
            0 <= kopecks <= MAX_RETAIL_PRICE_KOPECKS
            and kopecks == kopecks.to_integral_value()
        ):
            return int(kopecks)
    return None


def _catalog_cells(sheet, data: bytes, member: str):
    mapped = None
    prices = {}
    for row_number, columns in enumerate(sheet.iter_rows(max_col=MAX_COLUMNS), 1):
        if row_number > MAX_ROWS:
            raise CatalogError("workbook_limits")
        if mapped is None:
            mapped = _header(columns)
            if mapped is None and row_number == MAX_HEADER_ROWS:
                raise CatalogError("missing_catalog_headers")
            if mapped and "retail_price" in mapped:
                column = get_column_letter(mapped["retail_price"] + 1)
                prices = _price_literals(data, member, column)
            continue
        selected = {name: columns[index] for name, index in mapped.items()}
        if any(cell.value is not None for cell in selected.values()):
            rejected = {
                name for name, cell in selected.items() if cell.data_type in {"f", "e"}
            }
            values = {
                name: cell.value
                for name, cell in selected.items()
                if name not in rejected
            }
            price = selected.get("retail_price")
            if price is not None and price.value is not None:
                values["retail_price"] = prices.get(price.coordinate)
                values["retail_price_cell"] = price.coordinate
                if price.data_type != "n" or values["retail_price"] is None:
                    rejected.add("retail_price")
            link = selected.get("manufacturer_url")
            if (
                link is not None
                and link.hyperlink is not None
                and "manufacturer_url" not in rejected
            ):
                values["manufacturer_url"] = link.hyperlink.target
            yield row_number, values, rejected
    if mapped is None:
        raise CatalogError("missing_catalog_headers")


def _named_units(text: str) -> set[str]:
    return {
        unit
        for unit, expression in PACK_UNITS.items()
        if re.search(expression, text, re.IGNORECASE)
    }


def _unit(
    packaging: str, specs: str, names: str, category: str, description: str
) -> tuple[str | None, str | None]:
    if "текстил" in category.casefold() and TOWEL.search(names):
        return "штука", "reusable_towel"
    package_units = _named_units(packaging)
    spec_formats = " ".join(
        [*SPEC_UNITS.findall(specs), *SPEC_PHRASE_UNITS.findall(specs)]
    )
    if SMALL_CONSUMABLE.search(names):
        candidates = (package_units or _named_units(spec_formats)) & {
            "пачка",
            "коробка",
            "упаковка",
        }
        if len(candidates) == 1:
            return next(iter(candidates)), "declared_package"
        if not candidates and MULTIPACK_COUNT.fullmatch(packaging):
            return "упаковка", "declared_pack_count"
        return None, None
    for candidates, basis in (
        (package_units, "declared_package"),
        (_named_units(names), "named_container"),
        (
            _named_units(spec_formats) or (_named_units(specs) - {"упаковка", "штука"}),
            "specified_container",
        ),
        (_named_units(description) - {"упаковка", "штука"}, "described_container"),
    ):
        if len(candidates) == 1:
            return next(iter(candidates)), basis
        if candidates:
            return None, None
    if LIQUID_PACK.fullmatch(packaging) and (
        BOTTLED_COSMETIC.search(names)
        or (DEVELOPER.search(names) and INTERNAL_CATEGORY.search(category))
    ):
        return "флакон", "single_liquid_product"
    if (
        LIQUID_PACK.fullmatch(packaging)
        and INTERNAL_CATEGORY.search(category)
        and COLORANT.search(names)
    ):
        return "туба", "colorant_group"
    if (
        MASS_PACK.fullmatch(packaging)
        and COSMETICS_CATEGORY.search(category)
        and JAR_COSMETIC.search(names)
    ):
        return "банка", "solid_cosmetic_format"
    return None, None


def _purpose(
    category: str, names: str, description: str
) -> tuple[Purpose | None, str | None]:
    if INTERNAL_CATEGORY.search(category) or SMALL_CONSUMABLE.search(names):
        return "work", "internal_product_group"
    if COSMETICS_CATEGORY.search(category) or BOTTLED_COSMETIC.search(names):
        if PROFESSIONAL_USE.search(description):
            return "both", "documented_professional_use"
        return "sale", "retail_cosmetic_group"
    if TOOLS_CARE.search(f"{names} {description}"):
        return "work", "documented_internal_use"
    return None, None


def _variant(
    names: str, specs: str, system: CamouflageSystem | None
) -> tuple[str | None, bool]:
    source = f"{names} {specs}"
    if system == "american_crew":
        shades = {f"{left}/{right}" for left, right in SHADE_CODE.findall(source)}
    elif system == "kondor":
        shades = set(KONDOR_SHADE.findall(source))
    else:
        shades = {match.replace(" ", "") for match in SHADE_LABEL.findall(source)}
    sizes = {match.upper() for match in SIZE.findall(source)}
    if len(shades) > 1 or len(sizes) > 1:
        return None, True
    colors = {_label(value) for value in COLOR_VARIANT.findall(names)}
    values = [*sorted(shades), *sorted(sizes)]
    if not values and len(colors) == 1:
        values.extend(colors)
    return " / ".join(values) if values else None, False


def _camouflage_system(brand: str | None, names: str) -> CamouflageSystem | None:
    if _label(brand or "") == "american crew" and re.search(
        r"\bprecision blend\b", names, re.IGNORECASE
    ):
        return "american_crew"
    if _label(brand or "") == "kondor" and re.search(
        r"\bfast shade\b", names, re.IGNORECASE
    ):
        return "kondor"
    return None


def _normalize_row(
    row: int, values: dict[str, object], rejected: set[str]
) -> CatalogRow:
    category = _clean(values.get("category"), limit=120)
    original = _clean(values.get("original_name"), limit=250)
    name = _clean(values.get("name"), limit=160) or _clean(original, limit=160)
    brand = _clean(values.get("brand"), limit=120)
    packaging = _clean(values.get("packaging"), limit=120)
    description = _clean(values.get("description"), limit=1000)
    specs = _clean(values.get("specs"), limit=250) or ""
    names = " ".join(part for part in (name, original) if part)
    unit, unit_basis = _unit(
        packaging or "", specs, names, category or "", description or ""
    )
    purpose, purpose_basis = _purpose(
        category or "", names, f"{description or ''} {specs}"
    )
    system = _camouflage_system(brand, names)
    component: CamouflageComponent = "developer" if DEVELOPER.search(names) else "dye"
    variant, variant_uncertain = _variant(
        names, specs, system if component == "dye" else None
    )
    purchase_unit, purchase_factor = None, 1
    capacity = None
    attributes = {"характеристики из каталога": specs} if specs else {}

    if system:
        purpose, purpose_basis = "work", "verified_camouflage_material"
        volumes = {int(value) for value in VOLUME_ML.findall(packaging or "")}
        expected = (
            500 if component == "developer" else 40 if system == "american_crew" else 60
        )
        if volumes == {expected}:
            capacity = expected
            unit = "флакон" if component == "developer" else "туба"
            unit_basis = "verified_camouflage_container"
        if system == "american_crew" and component == "dye" and capacity is not None:
            precision_pack = THREE_TUBES.fullmatch(packaging or "")
            if precision_pack:
                attributes["исходная фасовка"] = packaging
                packaging = precision_pack.group(1)
                purchase_unit, purchase_factor = "коробка", 3

    review = [
        issue
        for value, issue in (
            (category, "category_required"),
            (name, "name_required"),
            (unit, "stock_unit_required"),
            (purpose, "purpose_required"),
        )
        if not value
    ]
    if system == "american_crew" and component == "dye" and purchase_factor != 3:
        review.append("precision_blend_pack_unconfirmed")
    if system and capacity is None:
        review.append("camouflage_capacity_unconfirmed")
    if variant_uncertain or (system and component == "dye" and not variant):
        review.append("variant_required")
    if rejected & {"category", "name", "original_name", "packaging"}:
        review.append("invalid_source_cell")

    price = values.get("retail_price")
    price_cell = values.get("retail_price_cell")
    identifiers = {
        "manufacturer_sku": _sku(values.get("manufacturer_sku")),
        "barcode": _barcode(values.get("barcode")),
        "manufacturer_url": _url(values.get("manufacturer_url")),
    }
    warnings = [
        issue
        for field, issue in (
            ("manufacturer_sku", "sku_omitted"),
            ("barcode", "barcode_omitted"),
            ("manufacturer_url", "manufacturer_url_omitted"),
        )
        if field in rejected
        or (values.get(field) not in (None, "") and identifiers[field] is None)
    ]
    if "retail_price" in rejected:
        warnings.append("invalid_retail_price")
        price = None
    elif price is not None and (
        purchase_factor > 1 or "precision_blend_pack_unconfirmed" in review
    ):
        warnings.append("retail_price_unit_unconfirmed")
        price = None

    product = ProductData(
        category=category,
        name=name,
        original_name=original,
        brand=brand,
        packaging=packaging,
        variant=variant,
        stock_unit=unit,
        purpose=purpose,
        purchase_unit=purchase_unit,
        purchase_factor=purchase_factor,
        **identifiers,
        description=description,
        attributes=attributes,
        retail_price_kopecks=price,
        camouflage_system=system if capacity is not None else None,
        camouflage_component=component if capacity is not None else None,
        container_capacity_ml=capacity,
    )
    fingerprint = hashlib.sha256(
        json.dumps(asdict(product), sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return CatalogRow(
        row,
        fingerprint,
        product,
        tuple(review),
        tuple(warnings),
        retail_price_cell=price_cell if price is not None else None,
        stock_unit_basis=unit_basis,
        purpose_basis=purpose_basis,
        suggested_purpose=("sale" if price is not None else "work")
        if purpose is None
        else None,
    )


def _template(path: Path) -> MappingFile:
    try:
        return MappingFile.model_validate_json(
            _read_bytes(path, MAX_MAPPING_BYTES, "invalid_mapping")
        )
    except ValidationError:
        raise CatalogError("invalid_mapping") from None


def _apply_decisions(
    rows: list[CatalogRow], source_sha: str, mapping: MappingFile | None
) -> list[CatalogRow]:
    if mapping is None:
        return rows
    if mapping.source_sha256 != source_sha:
        raise CatalogError("mapping_source_changed")
    by_row = {decision.row: decision for decision in mapping.rows}
    if len(by_row) != len(mapping.rows) or not by_row.keys() <= {
        row.row for row in rows
    }:
        raise CatalogError("invalid_mapping_rows")
    updated = []
    for row in rows:
        decision = by_row.get(row.row)
        if decision is None:
            updated.append(row)
            continue
        if row.fingerprint != decision.fingerprint:
            raise CatalogError("mapping_row_changed")
        updated.append(_apply_decision(row, decision))
    return updated


def _apply_decision(row: CatalogRow, decision: RowDecision) -> CatalogRow:
    values = decision.model_dump(
        exclude_none=True, exclude={"row", "fingerprint", "exclude"}
    )
    if decision.exclude:
        if values:
            raise CatalogError("invalid_mapping")
        return replace(row, excluded=True)
    limits = {"stock_unit": 40, "packaging": 120, "variant": 160, "purchase_unit": 40}
    for name, limit in limits.items():
        if name in values:
            values[name] = _clean(values[name], limit=limit)
            if not values[name]:
                raise CatalogError("invalid_mapping")
    product = replace(row.product, **values)
    if (
        "stock_unit" in values
        and SMALL_CONSUMABLE.search(
            " ".join((product.name or "", product.original_name or ""))
        )
        and (
            product.stock_unit not in {"пачка", "коробка", "упаковка"}
            or (
                row.stock_unit_basis == "declared_package"
                and row.product.stock_unit != product.stock_unit
            )
        )
    ):
        raise CatalogError("invalid_small_consumable_units")
    if product.purchase_factor > 1 and (
        not product.purchase_unit
        or not product.stock_unit
        or _label(product.purchase_unit) == _label(product.stock_unit)
    ):
        raise CatalogError("invalid_purchase_factor")
    if row.product.purchase_factor == 3 and (
        product.purchase_factor != 3
        or product.stock_unit != "туба"
        or product.purchase_unit != "коробка"
    ):
        raise CatalogError("invalid_precision_blend_units")
    if (
        row.product.camouflage_system is not None
        and product.stock_unit != row.product.stock_unit
    ):
        raise CatalogError("invalid_camouflage_units")
    resolved = {
        "purpose": "purpose_required",
        "stock_unit": "stock_unit_required",
        "packaging": "packaging_required",
        "variant": "variant_required",
    }
    removed = {resolved[field] for field in values.keys() & resolved.keys()}
    if (
        product.variant
        and product.packaging
        and product.stock_unit == "туба"
        and product.purchase_unit == "коробка"
        and product.purchase_factor == 3
    ):
        removed.add("precision_blend_pack_unconfirmed")
    warnings = row.warnings
    if product.retail_price_kopecks is not None and (
        product.purchase_factor > 1
        or (
            row.product.stock_unit is not None
            and _label(product.stock_unit or "") != _label(row.product.stock_unit)
        )
    ):
        product = replace(product, retail_price_kopecks=None)
        warnings += ("retail_price_unit_unconfirmed",)
    return replace(
        row,
        product=product,
        review=tuple(issue for issue in row.review if issue not in removed),
        warnings=warnings,
        retail_price_cell=row.retail_price_cell
        if product.retail_price_kopecks is not None
        else None,
        stock_unit_basis="operator_mapping"
        if "stock_unit" in values
        else row.stock_unit_basis,
        purpose_basis="operator_mapping" if "purpose" in values else row.purpose_basis,
        suggested_purpose=None if "purpose" in values else row.suggested_purpose,
    )


def _with_duplicates(rows: list[CatalogRow]) -> tuple[CatalogRow, ...]:
    named: dict[str, set[int]] = defaultdict(set)
    identified: dict[tuple[str, ...], set[int]] = defaultdict(set)
    qualifiers: dict[int, tuple[str, str, str]] = {}
    for row in rows:
        if row.excluded:
            continue
        product = row.product
        brand = _label(product.brand or "")
        qualifiers[row.row] = (
            brand,
            _label(product.packaging or ""),
            _label(product.variant or ""),
        )
        for name in (product.name, product.original_name):
            if name:
                named[_label(name)].add(row.row)
        if product.manufacturer_sku:
            identified[("sku", _label(product.manufacturer_sku))].add(row.row)
        if product.barcode:
            identified[("barcode", product.barcode)].add(row.row)

    duplicates: dict[int, set[int]] = defaultdict(set)

    def mark(left: int, right: int) -> None:
        for first, second in ((left, right), (right, left)):
            if len(duplicates[first]) < MAX_DUPLICATE_EXAMPLES:
                duplicates[first].add(second)

    for name in named.values():
        for left, right in combinations(sorted(name), 2):
            if all(
                not before or not after or before == after
                for before, after in zip(
                    qualifiers[left], qualifiers[right], strict=True
                )
            ):
                mark(left, right)
    for (kind, _value), group in identified.items():
        for left, right in combinations(sorted(group), 2):
            before, after = qualifiers[left][0], qualifiers[right][0]
            if kind == "barcode" or not before or not after or before == after:
                mark(left, right)
    return tuple(
        replace(row, duplicate_rows=tuple(sorted(duplicates.get(row.row, ()))))
        for row in rows
    )


def plan_workbook(workbook: Path, mapping: Path | None = None) -> CatalogPlan:
    if workbook.suffix.casefold() != ".xlsx":
        raise CatalogError("invalid_workbook")
    data = _read_bytes(workbook, MAX_SOURCE_BYTES, "workbook_size_or_access")
    member = _check_archive(data)
    source_sha = hashlib.sha256(data).hexdigest()
    try:
        # Native hyperlink targets are spreadsheet metadata, separate from cell text.
        book = load_workbook(
            BytesIO(data), read_only=False, data_only=False, keep_links=False
        )
        try:
            if CATALOG_SHEET not in book.sheetnames:
                raise CatalogError("missing_catalog_sheet")
            rows = [
                _normalize_row(number, values, rejected)
                for number, values, rejected in _catalog_cells(
                    book[CATALOG_SHEET], data, member
                )
            ]
        finally:
            book.close()
    except CatalogError:
        raise
    except Exception:  # noqa: BLE001
        raise CatalogError("invalid_workbook") from None
    if not rows:
        raise CatalogError("empty_catalog")
    mapped = _apply_decisions(rows, source_sha, _template(mapping) if mapping else None)
    return CatalogPlan(source_sha, _with_duplicates(mapped))


def _private_directory(path: Path, *, create: bool = True) -> Path:
    if path.is_symlink():
        raise CatalogError("unsafe_output_directory")
    target = path.resolve()
    if any((parent / ".git").exists() for parent in (target, *target.parents)):
        raise CatalogError("unsafe_output_directory")
    try:
        if create:
            target.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = target.stat()
        if (
            mode.st_uid != os.getuid()
            or not stat.S_ISDIR(mode.st_mode)
            or stat.S_IMODE(mode.st_mode) != 0o700
        ):
            raise CatalogError("unsafe_output_directory")
    except OSError:
        raise CatalogError("unsafe_output_directory") from None
    return target


def _private_file(file: Path) -> bool:
    mode = file.lstat()
    return (
        stat.S_ISREG(mode.st_mode)
        and stat.S_IMODE(mode.st_mode) == 0o600
        and mode.st_uid == os.getuid()
        and mode.st_nlink == 1
    )


def _save_json(directory: Path, filename: str, data: object) -> None:
    temporary = None
    target = directory / filename
    encoded = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    try:
        with NamedTemporaryFile(dir=directory, delete=False) as out:
            temporary = Path(out.name)
            out.write(encoded)
        try:
            os.link(temporary, target)
        except FileExistsError:
            if (
                not _private_file(target)
                or _read_bytes(target, MAX_SOURCE_BYTES, "output_exists") != encoded
            ):
                raise CatalogError("output_exists") from None
    except OSError:
        raise CatalogError("cannot_write_output") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save_plan(plan: CatalogPlan, output: Path) -> None:
    directory = _private_directory(output)
    base = {"version": SCHEMA_VERSION, "source_sha256": plan.source_sha256}
    prepared = [
        {
            "row": row.row,
            "fingerprint": row.fingerprint,
            "status": "excluded"
            if row.excluded
            else "ready"
            if row.ready
            else "review",
            "product": asdict(row.product),
            "retail_price_cell": row.retail_price_cell,
            "stock_unit_basis": row.stock_unit_basis,
            "purpose_basis": row.purpose_basis,
        }
        for row in plan.rows
    ]
    actionable = []
    price_warnings = {"invalid_retail_price", "retail_price_unit_unconfirmed"}
    for row in plan.rows:
        warnings = tuple(
            warning for warning in row.warnings if warning in price_warnings
        )
        if row.excluded or (row.ready and not warnings):
            continue
        actionable.append(
            {
                "row": row.row,
                "fingerprint": row.fingerprint,
                "reasons": row.review
                + (("possible_duplicate",) if row.duplicate_rows else ()),
                "warnings": warnings,
                "duplicate_rows": row.duplicate_rows,
                "suggested_purpose": row.suggested_purpose,
            }
        )
    prompts = {
        "category_required": "к какой категории относится товар?",
        "name_required": "какое название однозначно идентифицирует товар?",
        "stock_unit_required": "какая закрытая тара или целая упаковка является единицей учёта?",
        "purpose_required": "какое назначение подтверждено для позиции?",
        "possible_duplicate": "это один товар или разные варианты? подтвердите отличающий признак или идентификатор.",
        "variant_required": "какой размер или оттенок соответствует позиции?",
        "camouflage_capacity_unconfirmed": "каков номинальный объём одной ёмкости?",
        "precision_blend_pack_unconfirmed": "подтвердите номинал тубы и число туб в коробке.",
        "invalid_source_cell": "какое исходное значение следует указать в товарной строке?",
        "invalid_retail_price": "укажите однозначную числовую цену или оставьте её неизвестной.",
        "retail_price_unit_unconfirmed": "цена относится к одной складской единице или к наружной упаковке?",
    }
    questions = []
    for reason, question in prompts.items():
        rows = [
            item["row"]
            for item in actionable
            if reason in (*item["reasons"], *item["warnings"])
        ]
        if rows:
            questions.append({"reason": reason, "question": question, "rows": rows})
    _save_json(directory, "prepared-catalog.json", {**base, "rows": prepared})
    _save_json(
        directory,
        "catalog-review.json",
        {
            **base,
            "counts": {**plan.counts(), **plan.price_counts()},
            "reasons": dict(
                Counter(reason for item in actionable for reason in item["reasons"])
            ),
            "questions": questions,
            "rows": actionable,
        },
    )


def load_prepared_catalog(path: Path) -> CatalogPlan:
    try:
        directory = _private_directory(path.parent, create=False)
        target = directory / path.name
        if not _private_file(target):
            raise CatalogError("unsafe_prepared_catalog")
        prepared = PreparedCatalog.model_validate_json(
            _read_bytes(target, MAX_SOURCE_BYTES, "invalid_prepared_catalog")
        )
    except (OSError, ValidationError):
        raise CatalogError("invalid_prepared_catalog") from None
    if len({item.row for item in prepared.rows}) != len(prepared.rows):
        raise CatalogError("invalid_prepared_catalog")
    rows = tuple(
        CatalogRow(
            item.row,
            item.fingerprint,
            item.product,
            () if item.status == "ready" else ("preparation_pending",),
            (),
            excluded=item.status == "excluded",
            retail_price_cell=item.retail_price_cell,
            stock_unit_basis=item.stock_unit_basis,
            purpose_basis=item.purpose_basis,
        )
        for item in prepared.rows
    )
    return CatalogPlan(prepared.source_sha256, rows)


def local_database_url(settings: Settings) -> str:
    value = settings.database_url.get_secret_value()
    target = make_url(value)
    if (
        settings.environment != "local"
        or target.drivername != "postgresql+psycopg"
        or target.host not in {"127.0.0.1", "::1", "localhost"}
        or not target.database
        or (
            target.database != "barberopt"
            and not target.database.endswith(("_demo", "_test"))
        )
        or target.query
        or os.environ.get("PGHOSTADDR")
        or os.environ.get("PGSERVICE")
    ):
        raise CatalogError("dedicated_local_database_required")
    return value


def _existing_matches(record, request: ProductCreate) -> bool:
    if record.archived_at is not None or any(
        normalize_label(before or "") != normalize_label(after or "")
        for before, after in (
            (record.stock_unit, request.stock_unit),
            (record.brand, request.brand),
            (record.variant, request.variant),
            (record.packaging, request.packaging),
        )
    ):
        return False
    ids = (
        (record.normalized_sku, normalize_label(request.manufacturer_sku or "")),
        (record.normalized_barcode, request.barcode),
    )
    if any(before and after and before != after for before, after in ids):
        return False
    return any(before and before == after for before, after in ids) or (
        record.category_id == request.category_id
        and record.normalized_name == normalize_label(request.name)
    )


def apply_catalog(
    session: Session,
    *,
    organization_id: UUID,
    rows: tuple[CatalogRow, ...],
    source_sha256: str | None = None,
) -> dict[str, int]:
    from barberopt.inventory.access import lock_inventory
    from barberopt.inventory.catalog import (
        create_category,
        create_product,
        get_product,
        preview_duplicates,
        record_initial_retail_price,
    )
    from barberopt.inventory.models import InventoryCategory, InventoryProduct

    if session.get(Organization, organization_id) is None:
        raise CatalogError("organization_not_found")
    if source_sha256 is not None and not re.fullmatch(r"[a-f0-9]{64}", source_sha256):
        raise CatalogError("invalid_catalog_source")
    lock_inventory(session, organization_id)
    counts = {"created": 0, "unchanged": 0, "database_review": 0, "prices_applied": 0}
    for row in rows:
        if not row.ready:
            continue
        product = row.product
        origin = (
            f"xlsx:{source_sha256}:catalog:{row.row}"
            if source_sha256 is not None
            else None
        )
        price_source = None
        if source_sha256 is not None and product.retail_price_kopecks is not None:
            if (
                row.retail_price_cell is None
                or not re.fullmatch(rf"[A-Z]{{1,2}}{row.row}", row.retail_price_cell)
                or product.purchase_factor != 1
            ):
                raise CatalogError("invalid_retail_price_source")
            price_source = (
                f"xlsx:{CATALOG_SHEET}!{row.retail_price_cell}:{source_sha256}"
            )
        if origin is not None:
            known = session.scalars(
                select(InventoryProduct)
                .where(
                    InventoryProduct.organization_id == organization_id,
                    InventoryProduct.attributes[CATALOG_SOURCE_ATTRIBUTE].contains(
                        [origin]
                    ),
                )
                .limit(2)
            ).all()
            if known:
                if len(known) != 1 or known[0].archived_at is not None:
                    counts["database_review"] += 1
                    continue
                counts["prices_applied"] += record_initial_retail_price(
                    known[0], price=product.retail_price_kopecks, source=price_source
                )
                counts["unchanged"] += 1
                continue
        category = session.scalar(
            select(InventoryCategory).where(
                InventoryCategory.organization_id == organization_id,
                InventoryCategory.normalized_name == normalize_label(product.category),
            )
        )
        if category is not None and category.archived_at is not None:
            counts["database_review"] += 1
            continue
        with session.begin_nested() as savepoint:
            if category is None:
                category = create_category(
                    session, organization_id=organization_id, name=product.category
                )
            values = asdict(product)
            del values["category"]
            if values["retail_price_kopecks"] is None:
                del values["retail_price_kopecks"]
            requested = ProductCreate(category_id=category.id, **values)
            preview = preview_duplicates(
                session, organization_id=organization_id, product=requested
            )
            if preview.total == 1:
                record = get_product(
                    session,
                    organization_id=organization_id,
                    product_id=preview.candidates[0].id,
                )
                if _existing_matches(record, requested) and not any(
                    getattr(record, name) != getattr(requested, name)
                    for name in CAMOUFLAGE_FIELDS
                ):
                    if origin is not None:
                        sources = record.attributes.get(CATALOG_SOURCE_ATTRIBUTE, [])
                        record.attributes = {
                            **record.attributes,
                            CATALOG_SOURCE_ATTRIBUTE: [
                                *(sources if isinstance(sources, list) else []),
                                origin,
                            ],
                        }
                    counts["prices_applied"] += record_initial_retail_price(
                        record, price=product.retail_price_kopecks, source=price_source
                    )
                    counts["unchanged"] += 1
                    continue
            if preview.total:
                savepoint.rollback()
                counts["database_review"] += 1
                continue
            create_product(
                session,
                organization_id=organization_id,
                product=requested,
                catalog_source=origin,
                price_source=price_source,
            )
            counts["created"] += 1
            counts["prices_applied"] += product.retail_price_kopecks is not None
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(
        description="локальная подготовка складского каталога"
    )
    parser.add_argument("--workbook", required=True, type=Path)
    parser.add_argument("--mapping", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--organization-id", type=UUID)
    args = parser.parse_args()
    if args.apply != (args.organization_id is not None):
        parser.error("--apply и --organization-id используются вместе")
    try:
        plan = plan_workbook(args.workbook, args.mapping)
        if args.output_dir:
            save_plan(plan, args.output_dir)
        result = {**plan.counts(), **plan.price_counts()}
        if args.apply:
            url = local_database_url(Settings())
            engine = create_database_engine(url)
            try:
                factory = sessionmaker(engine)
                with factory.begin() as session:
                    result.update(
                        apply_catalog(
                            session,
                            organization_id=args.organization_id,
                            rows=plan.rows,
                            source_sha256=plan.source_sha256,
                        )
                    )
            finally:
                engine.dispose()
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except CatalogError as error:
        print(str(error), file=sys.stderr)
    except ValidationError:
        print("invalid_catalog_or_configuration", file=sys.stderr)
    except APIError as error:
        print(error.code, file=sys.stderr)
    except SQLAlchemyError:
        print("database_unavailable", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
