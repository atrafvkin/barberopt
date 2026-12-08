from datetime import date
from io import BytesIO

import pytest
import xlwt
from openpyxl import Workbook

from barberopt.integrations.dikidi_data.excel import ExcelImportError, parse_excel

DAY = date(2030, 1, 1)


def calendar(extension, *, sheet_name="01.01.2030"):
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
    write(1, 0, "10:00")
    write(
        1,
        1,
        "10:00 - 10:30    (800 RUB)\nТестовая персона\n+70000000000\n1) Стрижка Барбер",
    )
    write(2, 0, "10:05")
    write(2, 1, "10:05 - 10:15")
    book.save(stream)
    return stream.getvalue()


def read(payload, extension, *, start_date=DAY, end_date=DAY):
    return parse_excel(
        payload,
        filename=f"upload.{extension}",
        project_id="synthetic",
        start_date=start_date,
        end_date=end_date,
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
