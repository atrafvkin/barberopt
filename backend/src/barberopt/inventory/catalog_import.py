"""Prepare and, when explicitly requested, apply a local inventory catalogue."""

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, fields, replace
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
from openpyxl.worksheet.cell_range import CellRange
from openpyxl.xml.constants import ARC_CONTENT_TYPES
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from barberopt.config import Settings
from barberopt.db import create_database_engine
from barberopt.errors import APIError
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
SCHEMA_VERSION = 1

HEADERS = {
    "категория": "category",
    "бренд": "brand",
    "оригинальное название": "original_name",
    "название на русском": "name",
    "описание": "description",
    "характеристики": "specs",
    "фасовка": "packaging",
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
    "упаковка": r"\b(?:упаков(?:ка|ке|ки|ку|ок)|package)\b",
    "флакон": r"\bфлакон(?:а|е|ов|ы)?\b",
    "бутылка": r"\bбутыл(?:ка|ке|ки|ку|ок)\b",
    "банка": r"\bбанк(?:а|е|и|у|ок)\b",
    "туба": r"\b(?:туб(?:а|е|у|ы)?|тюбик(?:а|е|ов|и)?)\b",
    "канистра": r"\bканистр(?:а|е|у|ы)?\b",
    "баллон": r"\bбаллон(?:а|е|ов|ы)?\b",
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
SMALL_CONSUMABLE = re.compile(r"лезви|перчат|салфет|размешив", re.IGNORECASE)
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

type Purpose = Literal["sale", "work", "both"]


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


@dataclass(frozen=True, slots=True)
class CatalogRow:
    row: int
    fingerprint: str
    product: ProductData
    review: tuple[str, ...]
    warnings: tuple[str, ...]
    duplicate_rows: tuple[int, ...] = ()
    excluded: bool = False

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


def _check_archive(data: bytes) -> None:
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
            for sheet in workbook.sheets:
                if sheet.id:
                    relationship = workbook.rels[sheet.id]
                    if (
                        "chartsheet" not in relationship.Type
                        and relationship.target in names
                    ):
                        targets.append(relationship.target)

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


def _catalog_cells(sheet):
    mapped = None
    for row_number, columns in enumerate(sheet.iter_rows(max_col=MAX_COLUMNS), 1):
        if row_number > MAX_ROWS:
            raise CatalogError("workbook_limits")
        if mapped is None:
            mapped = _header(columns)
            if mapped is None and row_number == MAX_HEADER_ROWS:
                raise CatalogError("missing_catalog_headers")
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


def _unit(packaging: str | None, specs: str, names: str) -> str | None:
    candidates = {
        unit
        for unit, expression in PACK_UNITS.items()
        if re.search(expression, packaging or "", re.IGNORECASE)
    }
    if not candidates:
        evidence = " ".join(
            [*SPEC_UNITS.findall(specs), *SPEC_PHRASE_UNITS.findall(specs)]
        )
        candidates = {
            unit
            for unit, expression in PACK_UNITS.items()
            if re.search(expression, evidence, re.IGNORECASE)
        }
    if SMALL_CONSUMABLE.search(names):
        candidates &= {"пачка", "коробка", "упаковка"}
    return next(iter(candidates)) if len(candidates) == 1 else None


def _variant(names: str, specs: str, precision: bool) -> tuple[str | None, bool]:
    source = f"{names} {specs}"
    if precision:
        shades = {f"{left}/{right}" for left, right in SHADE_CODE.findall(source)}
    else:
        shades = {match.replace(" ", "") for match in SHADE_LABEL.findall(source)}
    sizes = {match.upper() for match in SIZE.findall(source)}
    if len(shades) > 1 or len(sizes) > 1:
        return None, True
    values = [*sorted(shades), *sorted(sizes)]
    return " / ".join(values) if values else None, False


def _normalize_row(
    row: int, values: dict[str, object], rejected: set[str]
) -> CatalogRow:
    category = _clean(values.get("category"), limit=120)
    original = _clean(values.get("original_name"), limit=250)
    name = _clean(values.get("name"), limit=160) or _clean(original, limit=160)
    brand = _clean(values.get("brand"), limit=120)
    packaging = _clean(values.get("packaging"), limit=120)
    specs = _clean(values.get("specs"), limit=500) or ""
    names = " ".join(part for part in (name, original) if part)
    precision = bool(
        brand
        and _label(brand) == "american crew"
        and re.search(r"\bprecision blend\b", names, re.IGNORECASE)
        and not re.search(
            r"проявител|активатор|activat|developer", names, re.IGNORECASE
        )
    )
    variant, variant_uncertain = _variant(names, specs, precision)
    unit = _unit(packaging, specs, names)
    purchase_unit, purchase_factor = None, 1
    precision_pack = THREE_TUBES.fullmatch(packaging or "") if precision else None
    if precision and variant and precision_pack:
        packaging = precision_pack.group(1)
        unit, purchase_unit, purchase_factor = "туба", "коробка", 3

    product = ProductData(
        category=category,
        name=name,
        original_name=original,
        brand=brand,
        packaging=packaging,
        variant=variant,
        stock_unit=unit,
        purpose=None,
        purchase_unit=purchase_unit,
        purchase_factor=purchase_factor,
        manufacturer_sku=_sku(values.get("manufacturer_sku")),
        barcode=_barcode(values.get("barcode")),
        manufacturer_url=_url(values.get("manufacturer_url")),
    )
    review = [
        issue
        for field, issue in (
            (category, "category_required"),
            (name, "name_required"),
            (packaging, "packaging_required"),
            (unit, "stock_unit_required"),
        )
        if not field
    ]
    review.append("purpose_required")
    if precision and purchase_factor != 3:
        review.append("precision_blend_pack_unconfirmed")
    if variant_uncertain or (precision and not variant):
        review.append("variant_required")
    if rejected & {"category", "name", "original_name", "packaging"}:
        review.append("invalid_source_cell")
    warnings = tuple(
        issue
        for field, issue in (
            ("manufacturer_sku", "sku_omitted"),
            ("barcode", "barcode_omitted"),
            ("manufacturer_url", "manufacturer_url_omitted"),
        )
        if field in rejected
        or (values.get(field) not in (None, "") and getattr(product, field) is None)
    )
    fingerprint = hashlib.sha256(
        json.dumps(asdict(product), sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return CatalogRow(row, fingerprint, product, tuple(review), warnings)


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
            or row.product.stock_unit not in {None, product.stock_unit}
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
    return replace(
        row,
        product=product,
        review=tuple(issue for issue in row.review if issue not in removed),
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
    _check_archive(data)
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
                for number, values, rejected in _catalog_cells(book[CATALOG_SHEET])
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


def _private_directory(path: Path) -> Path:
    if path.is_symlink():
        raise CatalogError("unsafe_output_directory")
    target = path.resolve()
    if any((parent / ".git").exists() for parent in (target, *target.parents)):
        raise CatalogError("unsafe_output_directory")
    try:
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = target.stat()
        if mode.st_uid != os.getuid() or mode.st_mode & 0o077:
            raise CatalogError("unsafe_output_directory")
    except OSError:
        raise CatalogError("unsafe_output_directory") from None
    return target


def _save_json(directory: Path, filename: str, data: object) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, delete=False
        ) as out:
            temporary = Path(out.name)
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.write("\n")
        temporary.replace(directory / filename)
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
        }
        for row in plan.rows
    ]
    actionable = [
        {
            "row": row.row,
            "fingerprint": row.fingerprint,
            "reasons": row.review
            + (("possible_duplicate",) if row.duplicate_rows else ()),
            "warnings": row.warnings,
            "duplicate_rows": row.duplicate_rows,
        }
        for row in plan.rows
        if not row.excluded and (not row.ready or row.warnings)
    ]
    _save_json(directory, "prepared-catalog.json", {**base, "rows": prepared})
    _save_json(
        directory,
        "catalog-review.json",
        {
            **base,
            "counts": plan.counts(),
            "reasons": dict(
                Counter(reason for item in actionable for reason in item["reasons"])
            ),
            "rows": actionable,
        },
    )


def local_database_url(settings: Settings) -> str:
    value = settings.database_url.get_secret_value()
    target = make_url(value)
    if (
        settings.environment != "local"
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


def _existing_matches(record, request) -> bool:
    values = request.model_dump(
        mode="json", exclude={"duplicate_confirmation", "category_id"}
    )
    return record.archived_at is None and all(
        getattr(record, field) == value for field, value in values.items()
    )


def apply_catalog(
    session: Session, *, organization_id: UUID, rows: tuple[CatalogRow, ...]
) -> dict[str, int]:
    from barberopt.inventory.access import lock_inventory
    from barberopt.inventory.catalog import (
        create_category,
        create_product,
        normalize_label,
        preview_duplicates,
    )
    from barberopt.inventory.catalog_schemas import ProductCreate
    from barberopt.inventory.models import InventoryCategory, InventoryProduct

    if session.get(Organization, organization_id) is None:
        raise CatalogError("organization_not_found")
    lock_inventory(session, organization_id)
    counts = {"created": 0, "unchanged": 0, "database_review": 0}
    for row in rows:
        if not row.ready:
            continue
        product = row.product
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
            values = {
                field.name: getattr(product, field.name)
                for field in fields(ProductData)
                if field.name != "category"
            }
            requested = ProductCreate(category_id=category.id, **values)
            matches = session.scalars(
                select(InventoryProduct).where(
                    InventoryProduct.organization_id == organization_id,
                    InventoryProduct.category_id == category.id,
                    InventoryProduct.normalized_name == normalize_label(product.name),
                )
            )
            if any(_existing_matches(record, requested) for record in matches):
                counts["unchanged"] += 1
                continue
            if preview_duplicates(
                session, organization_id=organization_id, product=requested
            ).candidates:
                savepoint.rollback()
                counts["database_review"] += 1
                continue
            create_product(session, organization_id=organization_id, product=requested)
            counts["created"] += 1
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
        result = plan.counts()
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
