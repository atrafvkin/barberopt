from datetime import date, timedelta
from io import BytesIO

import pytest
import xlwt
from openpyxl import Workbook

from barberopt.integrations.dikidi_data.excel import (
    MAX_UPLOAD_BYTES,
    ExcelImportError,
    parse_excel,
)

DAY = date(2030, 1, 1)


def calendar(
    extension, *, sheet_name="01.01.2030", merged=False, duplicate_header=False
):
    stream = BytesIO()
    if extension == "xls":
        book = xlwt.Workbook()
        sheet = book.add_sheet(sheet_name)
        write = sheet.write
    else:
        book = Workbook()
        sheet = book.active
        sheet.title = sheet_name

        def write(row, column, value):
            sheet.cell(row=row + 1, column=column + 1, value=value)

    write(0, 1, "Демо мастер")
    if duplicate_header:
        write(0, 2, "Демо мастер")
    write(1, 0, "10:00")
    appointment = (
        "10:00 - 10:30    (800 RUB)\nТестовая персона\n+70000000000\n1) Стрижка Барбер"
    )
    if extension == "xls" and merged:
        sheet.write_merge(1, 2, 1, 1, appointment)
    else:
        write(1, 1, appointment)
        if merged:
            sheet.merge_cells("B2:B3")
    write(2, 0, "10:05")
    if not merged:
        write(2, 1, "10:05 - 10:15")
    book.save(stream)
    return stream.getvalue()


def read(payload, extension, *, start_date=DAY, end_date=DAY, employee_bindings=None):
    return parse_excel(
        payload,
        filename=f"upload.{extension}",
        project_id="synthetic",
        start_date=start_date,
        end_date=end_date,
        employee_bindings=employee_bindings,
    )


@pytest.mark.parametrize("extension", ("xls", "xlsx"))
def test_calendar_always_holds_idless_visits_and_drops_customer_fields(extension):
    observation = read(calendar(extension), extension)
    assert observation.channel == "excel" and observation.visits.state == "partial"
    assert observation.schedule.state == "absent"
    (visit,) = observation.visits.rows
    assert (
        visit.external_id is visit.employee_external_id is visit.employee_label is None
    )
    assert visit.status == "unknown"
    assert visit.amount_minor == 80_000
    assert [line.name for line in visit.services] == ["Стрижка Барбер"]
    assert "Тестовая персона" not in repr(observation)
    assert "70000000000" not in repr(observation)


@pytest.mark.parametrize("extension", ("xls", "xlsx"))
def test_merged_calendar_uses_only_unique_explicit_header_binding(extension):
    proposed = read(
        calendar(extension, merged=True),
        extension,
        employee_bindings={"демо мастер": "worker-a"},
    )
    (appointment,) = proposed.visits.rows
    assert appointment.employee_external_id == "worker-a"
    assert appointment.external_id is appointment.employee_label is None
    assert appointment.reference == "r2-c1"

    ambiguous = read(
        calendar(extension, merged=True, duplicate_header=True),
        extension,
        employee_bindings={"Демо мастер": "worker-a"},
    )
    (appointment,) = ambiguous.visits.rows
    assert appointment.employee_external_id is None


def test_wrong_type_period_and_corrupt_file_have_safe_codes():
    with pytest.raises(ExcelImportError, match="unsupported_file_type"):
        read(calendar("xls"), "xlsx")
    with pytest.raises(ExcelImportError, match="period_not_covered"):
        read(
            calendar("xlsx"),
            "xlsx",
            start_date=date(2030, 2, 1),
            end_date=date(2030, 2, 1),
        )
    with pytest.raises(ExcelImportError, match="invalid_calendar_layout"):
        read(calendar("xls", sheet_name="unknown"), "xls")
    with pytest.raises(ExcelImportError, match="invalid_workbook"):
        read(b"PK\x03\x04" + bytes(12), "xlsx")
    with pytest.raises(ExcelImportError, match="upload_size"):
        read(bytes(MAX_UPLOAD_BYTES + 1), "xlsx")


def test_missing_calendar_dates_keep_the_export_partial():
    observation = read(calendar("xlsx"), "xlsx", end_date=DAY + timedelta(days=1))
    assert observation.file_days == (DAY,)
    assert observation.visits.state == "partial"
    assert len(observation.visits.rows) == 1
