"""Read the documented calendar layout in memory and retain no customer fields."""

import io
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import PurePath
from zipfile import ZipFile

import xlrd
from openpyxl import load_workbook
from xlrd.compdoc import CompDocError

from barberopt.integrations.dikidi_data.contracts import (
    MOSCOW,
    Observation,
    Section,
    ServiceLine,
    VisitObservation,
)
from barberopt.integrations.dikidi_data.normalize import (
    InvalidObservation,
    identifier,
    period,
    text,
)

MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_SHEETS = 62
MAX_WORKBOOK_CELLS = 250_000
MAX_ROWS = 2_000
MAX_COLUMNS = 100
MAX_EXPANDED_BYTES = 32 * 1024 * 1024

_OLE_SIGNATURE = bytes.fromhex("d0cf11e0a1b11ae1")
_KNOWN_XLS_CONTAINER = re.compile(r"Workbook corruption: seen\[\d+\] == 4")
_TIME = re.compile(r"\d{1,2}:\d{2}")
_BOOKING = re.compile(
    r"(?P<start>\d{1,2}:\d{2})\s*[-–—]\s*(?P<end>\d{1,2}:\d{2})"
    r"(?:\s*\((?P<price>[0-9 \u00a0\u202f]{1,14}(?:[.,]\d{1,2})?)\s+RUB\))?",
    re.IGNORECASE,
)
_PHONE_SHAPE = re.compile(r"\+?[\d\s()\-]{9,24}")
_NUMBERED_SERVICE = re.compile(r"(?:^|,\s*)\d{1,3}[.)]\s+")


class ExcelImportError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _bounds(rows: int, columns: int) -> None:
    if not 2 <= rows <= MAX_ROWS or not 2 <= columns <= MAX_COLUMNS:
        raise ExcelImportError("invalid_calendar_layout")


def _xlsx_sheets(payload: bytes) -> Iterator[tuple[str, int, int, Iterator[tuple]]]:
    stream = io.BytesIO(payload)
    with ZipFile(stream) as archive:
        files = archive.infolist()
        if (
            len(files) > 400
            or sum(entry.file_size for entry in files) > MAX_EXPANDED_BYTES
            or any(entry.flag_bits & 1 for entry in files)
        ):
            raise ExcelImportError("workbook_limits")
    stream.seek(0)
    workbook = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
    try:
        if not 1 <= len(workbook.worksheets) <= MAX_SHEETS:
            raise ExcelImportError("workbook_limits")
        for sheet in workbook.worksheets:
            rows, columns = sheet.max_row or 0, sheet.max_column or 0
            _bounds(rows, columns)
            yield (
                sheet.title,
                rows,
                columns,
                sheet.iter_rows(max_row=rows, max_col=columns, values_only=True),
            )
    finally:
        workbook.close()


def _xls_sheets(payload: bytes) -> Iterator[tuple[str, int, int, Iterator[tuple]]]:
    kwargs = {
        "file_contents": payload,
        "on_demand": True,
        "ragged_rows": True,
        "logfile": io.StringIO(),
    }
    try:
        book = xlrd.open_workbook(**kwargs)
    except CompDocError as error:
        if _KNOWN_XLS_CONTAINER.fullmatch(str(error)) is None:
            raise ExcelImportError("invalid_workbook") from None
        # The verified vendor export repeats a sector marker. The calendar validator
        # below still checks every sheet and row, including those outside the period.
        book = xlrd.open_workbook(ignore_workbook_corruption=True, **kwargs)
    try:
        if not 1 <= book.nsheets <= MAX_SHEETS:
            raise ExcelImportError("workbook_limits")
        for number in range(book.nsheets):
            sheet = book.sheet_by_index(number)
            _bounds(sheet.nrows, sheet.ncols)
            yield (
                sheet.name,
                sheet.nrows,
                sheet.ncols,
                (
                    tuple(
                        xlrd.xldate.xldate_as_datetime(cell.value, book.datemode).time()
                        if cell.ctype == xlrd.XL_CELL_DATE
                        else cell.value
                        for cell in sheet.row(index)
                    )
                    for index in range(sheet.nrows)
                ),
            )
            book.unload_sheet(number)
    finally:
        book.release_resources()


def _sheet_date(title: str) -> date:
    for pattern in ("%d.%m.%Y", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%y"):
        try:
            return datetime.strptime(title.strip(), pattern).date()
        except ValueError:
            continue
    raise ExcelImportError("invalid_calendar_layout")


def _clock(value: str | time) -> time:
    if isinstance(value, time) and value.second == value.microsecond == 0:
        return value
    if isinstance(value, str) and _TIME.fullmatch(value.strip()) is not None:
        return time.fromisoformat(value.strip().zfill(5))
    raise ExcelImportError("invalid_calendar_layout")


def _amount(value: str | None) -> int | None:
    if value is None:
        return None
    cleaned = re.sub(r"\s", "", value).replace(",", ".")
    return int(Decimal(cleaned) * 100)


def _services(lines: list[str]) -> tuple[ServiceLine, ...]:
    results: list[ServiceLine] = []
    for line in lines:
        marks = list(_NUMBERED_SERVICE.finditer(line))
        if not marks or marks[0].start() != 0:
            continue
        limits = [*(mark.start() for mark in marks[1:]), len(line)]
        for mark, limit in zip(marks, limits, strict=True):
            candidate = line[mark.end() : limit].strip()
            try:
                results.append(ServiceLine(text(candidate)))
            except InvalidObservation:
                continue
    return tuple(results)


def _entry(
    *, value: str, day: date, clock: time, row_index: int, column_index: int
) -> VisitObservation | None:
    if not isinstance(value, str) or len(value) > 2048:
        raise ExcelImportError("invalid_calendar_layout")
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    if not lines:
        return None
    shape = _BOOKING.fullmatch(lines[0])
    if shape is None:
        raise ExcelImportError("invalid_calendar_layout")
    start = datetime.combine(day, _clock(shape["start"]), tzinfo=MOSCOW)
    row_time = datetime.combine(day, clock, tzinfo=MOSCOW)
    if abs(start - row_time) >= timedelta(minutes=5):
        raise ExcelImportError("invalid_calendar_layout")
    end = datetime.combine(day, _clock(shape["end"]), tzinfo=MOSCOW)
    if end < start:
        end += timedelta(days=1)
    if not timedelta(0) < end - start <= timedelta(hours=24):
        raise ExcelImportError("invalid_calendar_layout")
    if len(lines) == 1 and shape["price"] is None:
        return None
    if len(lines) < 3 or shape["price"] is None:
        raise ExcelImportError("invalid_calendar_layout")
    if _PHONE_SHAPE.fullmatch(lines[2]) is not None:
        service_lines = lines[3:]
    elif _NUMBERED_SERVICE.match(lines[2]) is not None:
        service_lines = lines[2:]
    else:
        raise ExcelImportError("invalid_calendar_layout")
    return VisitObservation(
        external_id=None,
        employee_external_id=None,
        starts_at=start,
        ends_at=end,
        services=_services(service_lines),
        amount_minor=_amount(shape["price"]),
        reference=f"r{row_index}-c{column_index}",
    )


def _sheet_records(
    rows: Iterator[Sequence], day: date, employee_bindings: Mapping[str, str]
) -> Iterator[VisitObservation]:
    header = next(rows, ())
    if len(header) < 2 or header[0] not in (None, "") or not any(header[1:]):
        raise ExcelImportError("invalid_calendar_layout")
    active = {
        index
        for index, value in enumerate(header[1:], 1)
        if isinstance(value, str) and value.strip()
    }
    if not active or any(
        header[index] not in (None, "") and index not in active
        for index in range(1, len(header))
    ):
        raise ExcelImportError("invalid_calendar_layout")

    known_columns = {}
    if employee_bindings:
        labels = {
            column: " ".join(header[column].split()).casefold() for column in active
        }
        occurrences = Counter(labels.values())
        known_columns = {
            column: employee_bindings[label]
            for column, label in labels.items()
            if occurrences[label] == 1 and label in employee_bindings
        }
    previous: datetime | None = None
    for row_index, row in enumerate(rows, 2):
        clock = _clock(row[0])
        entry_time = datetime.combine(day, clock)
        if (
            previous is not None
            and not 0 < (entry_time - previous).total_seconds() <= 3600
        ):
            raise ExcelImportError("invalid_calendar_layout")
        previous = entry_time
        for column_index, value in enumerate(row[1:], 1):
            if value is None or value == "":
                continue
            if column_index not in active:
                raise ExcelImportError("invalid_calendar_layout")
            proposal = _entry(
                value=value,
                day=day,
                clock=clock,
                row_index=row_index,
                column_index=column_index,
            )
            if proposal is not None:
                yield replace(
                    proposal, employee_external_id=known_columns.get(column_index)
                )


def parse_excel(
    payload: bytes,
    *,
    filename: str,
    project_id: str,
    start_date: date,
    end_date: date,
    employee_bindings: Mapping[str, str] | None = None,
) -> Observation:
    """Return review-only calendar entries without inferring identity or visit status."""
    if type(payload) is not bytes or not 0 < len(payload) <= MAX_UPLOAD_BYTES:
        raise ExcelImportError("upload_size")
    checked_bindings = {}
    try:
        period(start_date, end_date)
        for label, linked_id in (employee_bindings or {}).items():
            key = text(label).casefold()
            external_id = identifier(linked_id)
            if (
                external_id is None
                or key in checked_bindings
                or len(checked_bindings) >= MAX_COLUMNS
            ):
                raise InvalidObservation("invalid_employee_binding")
            checked_bindings[key] = external_id
        if identifier(project_id) is None:
            raise InvalidObservation("invalid_source")
    except InvalidObservation as error:
        raise ExcelImportError(error.code) from None
    suffix = PurePath(filename).suffix.casefold()
    if suffix == ".xls" and payload.startswith(_OLE_SIGNATURE):
        sheets = _xls_sheets(payload)
    elif suffix == ".xlsx" and payload.startswith(b"PK\x03\x04"):
        sheets = _xlsx_sheets(payload)
    else:
        raise ExcelImportError("unsupported_file_type")

    candidates: list[VisitObservation] = []
    count = 0
    days: set[date] = set()
    try:
        for name, rows, columns, source_rows in sheets:
            day = _sheet_date(name)
            if day in days:
                raise ExcelImportError("invalid_calendar_layout")
            days.add(day)
            count += rows * columns
            if count > MAX_WORKBOOK_CELLS:
                raise ExcelImportError("workbook_limits")
            for proposal in _sheet_records(source_rows, day, checked_bindings):
                if start_date <= day <= end_date:
                    candidates.append(proposal)
    except ExcelImportError:
        raise
    except Exception:  # noqa: BLE001
        # Reader errors can include the source filename, formula or cell contents.
        raise ExcelImportError("invalid_workbook") from None
    finally:
        sheets.close()
    required = {
        date.fromordinal(number)
        for number in range(start_date.toordinal(), end_date.toordinal() + 1)
    }
    covered_days = tuple(sorted(required & days))
    if not covered_days:
        raise ExcelImportError("period_not_covered")
    return Observation(
        project_id=project_id,
        start_date=start_date,
        end_date=end_date,
        channel="excel",
        visits=Section("partial", tuple(candidates)),
        file_days=covered_days,
    )
