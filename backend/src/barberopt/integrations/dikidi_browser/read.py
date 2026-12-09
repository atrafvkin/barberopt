"""Read fields from visible DIKIDI controls; never collect customer fields."""

import calendar
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from time import monotonic
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from barberopt.integrations.dikidi_data.contracts import (
    MOSCOW,
    DayEvidence,
    EmployeeObservation,
    Interval,
    ScheduleDay,
    Section,
    ServiceLine,
    ServiceObservation,
    VisitObservation,
    normalize_visit_status,
)

from .session import BrowserTemporaryError, company_url, matches_company

if TYPE_CHECKING:
    from playwright.sync_api import Page

MONTHS = (
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
)
MONTHS_GENITIVE = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)
SCHEDULE_FILTER = ".sch_filter button.dropdown-toggle"
STAFF_OPTIONS = (
    '.sch_filter ul.dropdown-menu.inner .option-item[data-value^="item master "]'
)
SCHEDULE_MONTH = ".sch_months--val"
SCHEDULE_ROW = ".sch_sheet--row"
CATALOGUE_MORE = ".company-services-table:visible tr.more"
CATALOGUE_MAX_EXPANSIONS = 4
CATALOGUE_MORE_LABEL = re.compile(
    r"^\s*(?:(?:показать|загрузить)\s+)?ещ[её](?:\s+услуги)?\s*$", re.IGNORECASE
)
JOURNAL = ".journal458[data-datetime]"
RECORD = ".journal458-record"
DIALOG = ".modal.journal-record"

STAFF_JS = r"""rows => rows.map(row => {
    const status = row.querySelector("td.status");
    const label = status?.innerText.trim() || status?.querySelector("[title]")?.title;
    return {
        id: row.id.match(/^master-([1-9]\d{0,15})$/)?.[1],
        name: row.querySelector(".username a")?.innerText.trim(),
        category: row.getAttribute("data-category") || null,
        group: row.getAttribute("data-group") || null,
        status: label || null,
    };
})"""

CATALOGUE_SNAPSHOT_JS = r"""({expectedUrl, expectedCaption, previousIds}) => {
    const here = new URL(location.href);
    const expected = new URL(expectedUrl);
    const project = here.searchParams.getAll('company');
    if (here.origin !== expected.origin || here.pathname !== expected.pathname ||
        project.length !== 1 || project[0] !== expected.searchParams.get('company')) return null;
    const visible = el => el && el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
    const text = el => visible(el) ? el.innerText.trim().replace(/\s+/g, ' ') : null;
    const inScope = el => {
        for (let node = el; node; node = node.parentElement) {
            for (const attr of ['data-company', 'data-company-id']) {
                const key = node.getAttribute(attr);
                if (key && key !== project[0]) return false;
            }
        }
        return true;
    };
    const tables = [...document.querySelectorAll('.company-services-table')].filter(visible);
    if (tables.length !== 1) return null;
    const table = tables[0];
    if (!inScope(table) || table.closest('[aria-busy="true"]')) return null;
    const caption = [...document.querySelectorAll('.company-name')].filter(visible).map(text);
    if (expectedCaption?.length && JSON.stringify(caption) !== JSON.stringify(expectedCaption)) return null;

    const entries = [...table.querySelectorAll('tbody tr[id]')]
        .filter(row => visible(row) && row.closest('table') === table);
    if (!entries.every(inScope)) return null;
    const rows = entries.map(row => ({
        id: /^[1-9]\d{0,15}$/.test(row.id) ? row.id : null,
        name: text(row.querySelector('td.value a')),
        category: text(row.querySelector('td.category')),
        price: text(row.querySelector('td.prices')),
    }));
    const seen = new Map();
    const conflicts = new Set();
    for (const row of rows) {
        if (!row.id || !row.name || row.name.length > 200) continue;
        const fields = JSON.stringify([row.name, row.category, row.price]);
        if (seen.has(row.id) && seen.get(row.id) !== fields) conflicts.add(row.id);
        seen.set(row.id, fields);
    }
    const ids = [...seen.keys()].filter(id => !conflicts.has(id));
    if (previousIds && (ids.length <= previousIds.length || previousIds.some(id => !ids.includes(id)))) return null;
    const container = table.closest('.company-services') || table;
    const empty = !rows.length && [...container.querySelectorAll('td,p,span,div')].some(el =>
        el.childElementCount === 0 && /^(нет услуг|услуги не найдены)[.!]?$/i.test(text(el) || ''));
    return {rows, ids, caption, empty, hasMore: Boolean(table.querySelector('tr.more')),
        hasPagination: Boolean(container.querySelector('.pagination'))};
}"""

STAFF_SELECTION_JS = r"""() =>
    [...document.querySelectorAll('.sch_filter select option:checked')]
        .map(el => el.value.match(/^item master ([1-9]\d{0,15})$/)?.[1])
        .filter(Boolean)"""

STAFF_OPTIONS_JS = r"""() =>
    [...document.querySelectorAll('.sch_filter select option')]
        .map(el => el.value.match(/^item master ([1-9]\d{0,15})$/)?.[1])
        .filter(Boolean)"""

SINGLE_STAFF_GRID_JS = r"""({id, previousRows}) => {
    const selected = [...document.querySelectorAll('.sch_filter select option:checked')]
        .filter(e => e.value.startsWith('item master '));
    const rows = [...document.querySelectorAll('.sch_sheet--row')]
        .filter(el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible');
    return selected.length === 1 && selected[0].value === 'item master ' + id
        && rows.length === 1 && !previousRows.includes(rows[0]);
}"""

MONTH_GRID_REFRESH_JS = r"""({previousRows, previousCaption, count}) => {
    const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
    const heading = document.querySelector('.sch_months--val');
    if (!heading || heading.innerText.trim() === previousCaption) return false;
    const days = [...document.querySelectorAll('.sch_day--number')].filter(visible);
    if (days.length !== count || !days.every((el, i) => el.innerText.trim() === String(i + 1))) {
        return false;
    }
    const rows = [...document.querySelectorAll('.sch_sheet--row')].filter(visible);
    return rows.length > 0 && rows.every(row => !previousRows.includes(row) &&
        [...row.children].filter(cell => cell.classList.contains('sch_sheet--cell')).length === count
    );
}"""

SCHEDULE_ROWS_JS = r"""() => {
    const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
    const days = [...document.querySelectorAll('.sch_day--number')]
        .filter(visible).map(el => el.innerText.trim());
    const rows = [...document.querySelectorAll('.sch_sheet--row')].filter(visible);
    const cells = rows.length === 1 ?
        [...rows[0].children].filter(el => el.classList.contains('sch_sheet--cell')) : [];
    return {
        days,
        cells: cells.map(cell => {
            if (!visible(cell)) return {working: false, off: false, starts: [], ends: []};
            return {
                working: cell.classList.contains('sch_sheet--cell-working'),
                off: /^(выходной|нерабочий день)$/i.test((cell.getAttribute('aria-label') ||
                    cell.getAttribute('title') || '').trim()),
                starts: [...cell.querySelectorAll('.sch_sheet--work_from')]
                    .filter(visible).map(el => el.innerText.trim()),
                ends: [...cell.querySelectorAll('.sch_sheet--work_to')]
                    .filter(visible).map(el => el.innerText.trim()),
            };
        }),
    };
}"""

CARD_JS = r"""cards => {
    const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
    return cards.map(card => ({
        id: card.getAttribute('data-record-id'),
        employee: card.getAttribute('data-item-id'),
        columnEmployee: card.closest('.journal458-item[data-item-id]')?.getAttribute('data-item-id'),
        startsAt: card.getAttribute('data-date'),
        duration: card.getAttribute('data-duration'),
        hasService: [...card.querySelectorAll('.journal458-record-service')]
            .some(label => visible(label) && label.closest('.journal458-record') === card),
    }));
}"""

JOURNAL_DATE_JS = r"""({date, day, month}) => {
    const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
    const journal = document.querySelector('.journal458[data-datetime]');
    const caption = journal?.querySelector('.journal458-calendar-date');
    if (!caption || !visible(caption)) return false;
    const match = caption.innerText.trim().match(/(?:^|,\s*)(\d{1,2})\s+([а-яё]+)$/i);
    if (!match || Number(match[1]) !== day || match[2].toLowerCase() !== month) return false;

    // The root's original date can stay unchanged as the journal switches days.
    const dates = new URL(location.href).searchParams.getAll('date');
    const active = dates.length === 0 ? journal.getAttribute('data-datetime').slice(0, 10)
        : dates.length === 1 ? dates[0] : null;
    if (active !== date) return false;

    const cards = [...journal.querySelectorAll('.journal458-record')].filter(card =>
        visible(card) && [...card.querySelectorAll('.journal458-record-service')]
            .some(label => visible(label) && label.closest('.journal458-record') === card));
    return cards.every(card => card.getAttribute('data-date')?.slice(0, 10) === date);
}"""

DETAIL_JS = r"""(dialog, recordId) => {
    const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
    if (dialog.closest('[aria-busy="true"]')) return null;
    const markers = [...dialog.querySelectorAll('.sms-status[data-record-id]')].filter(visible);
    if (markers.length !== 1 || markers[0].getAttribute('data-record-id') !== recordId) return null;
    const choices = [...dialog.querySelectorAll('button[data-client-status-id]')]
        .filter(visible).map(el => {
            const signals = [el.getAttribute('aria-pressed'), el.getAttribute('aria-selected')];
            const selected = el.classList.contains('active') || signals.includes('true');
            return {selected, conflicting: selected && signals.includes('false'), label: el.innerText.trim()};
        });
    const statuses = choices.some(choice => choice.conflicting) ? [] :
        choices.filter(choice => choice.selected).map(choice => choice.label);
    const sections = [...dialog.querySelectorAll(".services")].filter(visible);
    const section = sections.length === 1 ? sections[0] : null;
    const rows = section ? [...section.querySelectorAll('.service-item')] : [];
    const outside = [...dialog.querySelectorAll('.services .service-item[data-service-id]')]
        .some(item => /^[1-9]\d{0,15}$/.test(item.getAttribute('data-service-id') || '') &&
            !section?.contains(item));
    const lines = rows
        .filter(visible).map(item => {
            const price = item.querySelector(".info-price input[name$='[price]']");
            const cost = item.querySelector(".info-cost input[name$='[cost]']");
            const costHidden = Boolean(cost && !visible(cost));
            const discount = item.querySelector(".info-discount-sum input");
            const label = item.querySelector(".service-select .filter-option")
                || item.querySelector(".service-select button.dropdown-toggle");
            return {
                id: item.getAttribute("data-service-id"),
                name: label && visible(label) ? label.innerText.trim() : null,
                price: price && visible(price) ? price.value : null,
                cost: cost && !costHidden ? cost.value : null,
                costHidden,
                discount: discount && visible(discount) ? discount.value : null,
            };
        });
    return {
        statuses,
        lines,
        rowCount: rows.length,
        servicesReady: Boolean(section?.matches('.services.clearfix') &&
            !section.closest('[aria-busy="true"]') && !outside && !lines.some(line => line.costHidden)),
    };
}"""


def identifier(value: str | None) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,15}", value):
        return value
    return None


def label(value: str | None) -> str | None:
    text = " ".join((value or "").split())
    return text if 0 < len(text) <= 200 else None


def money(value: str | None) -> int | None:
    text = (value or "").strip()
    match = re.fullmatch(
        r"([0-9][0-9 \u00a0\u202f]*)(?:[,.]([0-9]{1,2}))?\s*(?:₽|р\.?|руб\.?)?",
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    rubles = re.sub(r"\s+", "", match[1])
    if len(rubles) > 10:
        return None
    return int(rubles) * 100 + int((match[2] or "").ljust(2, "0"))


def employees(page: "Page") -> Section[EmployeeObservation]:
    rows = page.locator(".company-masters table tbody > tr[id^='master-']:visible")
    extracted = rows.evaluate_all(STAFF_JS)
    clean = []
    for row in extracted:
        employee_id = identifier(row.get("id"))
        name = label(row.get("name"))
        if employee_id and name:
            status = (row["status"] or "").casefold()
            active = {
                "активен": True,
                "работает": True,
                "действует": True,
                "неактивен": False,
                "не работает": False,
                "отключён": False,
            }.get(status)
            clean.append(
                EmployeeObservation(
                    employee_id,
                    name,
                    label(row["category"]),
                    label(row["group"]),
                    active,
                )
            )
    identities = {row.external_id for row in clean}
    complete = bool(clean) and len(identities) == len(clean) == len(extracted)
    if not extracted:
        complete = has_empty_message(
            page, ".company-masters", r"нет сотрудников|сотрудники не найдены"
        )
    return Section(
        "complete" if complete else "partial",
        tuple(clean) if len(identities) == len(clean) else (),
    )


def services(
    page: "Page", project_id: str, timeout: Callable[[], int]
) -> Section[ServiceObservation]:
    scope = {"expectedUrl": company_url("services", project_id)}
    snapshot = page.evaluate(CATALOGUE_SNAPSHOT_JS, scope)
    if snapshot is None:
        return Section("partial")
    scope["expectedCaption"] = snapshot["caption"]
    for _ in range(CATALOGUE_MAX_EXPANSIONS):
        if not snapshot["hasMore"] or not snapshot["ids"]:
            break
        control = page.locator(
            f"{CATALOGUE_MORE} :is(a, button, [role=button]):visible"
        ).filter(has_text=CATALOGUE_MORE_LABEL)
        if control.count() != 1 or not matches_company(
            page.url, "services", project_id
        ):
            break
        try:
            control.click(timeout=min(timeout(), 5_000))
            candidate = page.wait_for_function(
                CATALOGUE_SNAPSHOT_JS,
                arg={**scope, "previousIds": snapshot["ids"]},
                timeout=min(timeout(), 5_000),
            )
            try:
                expanded = candidate.json_value()
            finally:
                candidate.dispose()
        except PlaywrightError:
            break
        snapshot = expanded

    reached_end = not snapshot["hasMore"] and not snapshot["hasPagination"]
    clean = {}
    conflicted = set()
    unrecognized = False
    for row in snapshot["rows"]:
        service_id = identifier(row.get("id"))
        name = label(row.get("name"))
        if not service_id or not name:
            unrecognized = True
            continue
        service = ServiceObservation(
            service_id, name, label(row["category"]), money(row["price"])
        )
        if service_id in clean and clean[service_id] != service:
            conflicted.add(service_id)
        clean[service_id] = service
    complete = reached_end and bool(clean) and not (unrecognized or conflicted)
    if snapshot["empty"]:
        complete = reached_end
    return Section(
        "complete" if complete else "partial",
        tuple(row for key, row in clean.items() if key not in conflicted),
    )


def has_empty_message(page: "Page", container: str, pattern: str) -> bool:
    selector = re.compile(rf"^(?:{pattern})[.!]?$", re.IGNORECASE)
    return (
        page.locator(container).get_by_text(selector).filter(visible=True).count() > 0
    )


def month_key(text: str) -> tuple[int, int] | None:
    match = re.fullmatch(r"([а-яё]+)\s+([0-9]{4})(?:\s+г\.?)?", text.strip().casefold())
    if not match:
        return None
    word, year = match.groups()
    for i, labels in enumerate(zip(MONTHS, MONTHS_GENITIVE, strict=True), 1):
        if word in labels:
            return int(year), i
    return None


def browse_month(
    page: "Page", target: tuple[int, int], timeout: Callable[[], int]
) -> bool:
    month = page.locator(SCHEDULE_MONTH)
    if month.count() != 1:
        return False
    current_text = month.inner_text(timeout=timeout()).strip()
    current = month_key(current_text)
    if current is None:
        return False

    diff = (target[0] - current[0]) * 12 + target[1] - current[1]
    if abs(diff) > 12:
        return False
    arrow = ".sch_months--next" if diff > 0 else ".sch_months--prev"
    step = 1 if diff > 0 else -1
    for _ in range(abs(diff)):
        control = page.locator(f"{arrow}:visible")
        if control.count() != 1:
            return False
        year, month_index = divmod(current[0] * 12 + current[1] - 1 + step, 12)
        next_month = (year, month_index + 1)
        previous_rows = page.locator(SCHEDULE_ROW).element_handles()
        if not previous_rows:
            return False
        try:
            control.click(timeout=timeout())
            # The month heading can change while the grid still shows the previous month.
            page.wait_for_function(
                MONTH_GRID_REFRESH_JS,
                arg={
                    "previousRows": previous_rows,
                    "previousCaption": current_text,
                    "count": calendar.monthrange(*next_month)[1],
                },
                timeout=timeout(),
            )
        except PlaywrightTimeout:
            return False
        finally:
            for row in previous_rows:
                row.dispose()
        current_text = month.inner_text(timeout=timeout()).strip()
        if month_key(current_text) != next_month:
            return False
        current = next_month
    return current == target


def schedule_options(page: "Page", timeout: Callable[[], int]) -> tuple[str, ...]:
    button = page.locator(SCHEDULE_FILTER)
    if button.count() != 1:
        return ()
    if button.get_attribute("aria-expanded", timeout=timeout()) != "true":
        button.click(timeout=timeout())
    values = page.locator(STAFF_OPTIONS + ":visible").evaluate_all(
        'nodes => nodes.map(node => node.getAttribute("data-value"))'
    )
    ids = tuple(
        value.removeprefix("item master ") for value in values if isinstance(value, str)
    )
    if (
        len(ids) != len(values)
        or any(identifier(x) is None for x in ids)
        or len(set(ids)) != len(ids)
    ):
        return ()
    return ids


def select_employee(
    page: "Page", employee_id: str, roster_count: int, timeout: Callable[[], int]
) -> bool:
    previous = page.evaluate(STAFF_SELECTION_JS)
    if roster_count == 1 and previous == [employee_id]:
        return page.locator(f"{SCHEDULE_ROW}:visible").count() == 1
    menu = page.locator(SCHEDULE_FILTER)
    if roster_count > 1 and previous == [employee_id]:
        if menu.get_attribute("aria-expanded", timeout=timeout()) != "true":
            menu.click(timeout=timeout())
        all_staff = page.locator(
            '.sch_filter ul.dropdown-menu.inner .option-group[data-value="all"]:visible'
        )
        if all_staff.count() != 1:
            return False
        all_staff.click(timeout=timeout())
        try:
            page.wait_for_function(
                """count => {
                    const checked = [...document.querySelectorAll('.sch_filter select option:checked')]
                        .filter(e => e.value.startsWith('item master '));
                    const rows = [...document.querySelectorAll('.sch_sheet--row')]
                        .filter(el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible');
                    return checked.length === count && rows.length === count;
                }""",
                arg=roster_count,
                timeout=min(timeout(), 5_000),
            )
        except PlaywrightTimeout:
            return False
    if menu.get_attribute("aria-expanded", timeout=timeout()) != "true":
        menu.click(timeout=timeout())
    option = page.locator(
        f'{STAFF_OPTIONS}[data-value="item master {employee_id}"]:visible'
    )
    if option.count() != 1:
        return False
    previous_rows = page.locator(SCHEDULE_ROW).element_handles()
    if not previous_rows:
        return False
    try:
        option.click(timeout=min(timeout(), 5_000))
        page.wait_for_function(
            SINGLE_STAFF_GRID_JS,
            arg={"id": employee_id, "previousRows": previous_rows},
            timeout=min(timeout(), 5_000),
        )
    except PlaywrightTimeout:
        return False
    finally:
        for row in previous_rows:
            row.dispose()
    return True


def schedule_day(employee_id: str, day: date, cell: dict) -> ScheduleDay:
    if not cell["working"]:
        day_off = cell["off"] and not (
            any(cell.get("starts", ())) or any(cell.get("ends", ()))
        )
        return ScheduleDay(employee_id, day, day_off=day_off, complete=day_off)

    starts = cell["starts"]
    ends = cell["ends"]
    intervals = []
    if not starts or len(starts) != len(ends) or cell["off"]:
        return ScheduleDay(employee_id, day, complete=False)
    for begin, end in zip(starts, ends, strict=True):
        if not re.fullmatch(r"\d{1,2}:\d{2}", begin) or not re.fullmatch(
            r"\d{1,2}:\d{2}", end
        ):
            return ScheduleDay(employee_id, day, complete=False)
        try:
            starts_at = datetime.combine(
                day, time.fromisoformat(begin.zfill(5)), tzinfo=MOSCOW
            )
            if end == "24:00":
                ends_at = datetime.combine(
                    day + timedelta(days=1), time.min, tzinfo=MOSCOW
                )
            else:
                ends_at = datetime.combine(
                    day, time.fromisoformat(end.zfill(5)), tzinfo=MOSCOW
                )
        except ValueError:
            return ScheduleDay(employee_id, day, complete=False)
        if starts_at >= ends_at:
            return ScheduleDay(employee_id, day, complete=False)
        intervals.append(Interval(starts_at, ends_at))
    intervals.sort(key=lambda interval: interval.starts_at)
    if any(left.ends_at > right.starts_at for left, right in pairwise(intervals)):
        return ScheduleDay(employee_id, day, complete=False)
    return ScheduleDay(employee_id, day, tuple(intervals))


def calendar_dates(start_date: date, end_date: date) -> Iterable[date]:
    for offset in range((end_date - start_date).days + 1):
        yield start_date + timedelta(days=offset)


def schedule(
    page: "Page",
    start: date,
    end: date,
    timeout: Callable[[], int],
    *,
    max_employees: int | None = None,
) -> Section[ScheduleDay]:
    dates_by_month: dict[tuple[int, int], list[date]] = {}
    for day in calendar_dates(start, end):
        dates_by_month.setdefault((day.year, day.month), []).append(day)
    results = []
    evidence = {
        day: DayEvidence(day, scope_confirmed=False)
        for day in calendar_dates(start, end)
    }
    for target, days in dates_by_month.items():
        if not browse_month(page, target, timeout):
            break
        roster = schedule_options(page, timeout)
        if not roster:
            continue
        available = page.evaluate(STAFF_OPTIONS_JS)
        roster_complete = len(available) == len(roster) and set(available) == set(
            roster
        )
        by_day: dict[date, list[ScheduleDay]] = {day: [] for day in days}
        for employee_id in roster[:max_employees]:
            try:
                if not select_employee(page, employee_id, len(available), timeout):
                    continue
            except PlaywrightTimeout:
                continue
            data = page.evaluate(SCHEDULE_ROWS_JS)
            expected_count = calendar.monthrange(*target)[1]
            header = [str(d) for d in range(1, expected_count + 1)]
            if data["days"] != header or len(data["cells"]) != expected_count:
                continue
            for day in days:
                item = schedule_day(employee_id, day, data["cells"][day.day - 1])
                by_day[day].append(item)
                results.append(item)
        for day, rows in by_day.items():
            evidence[day] = DayEvidence(
                day,
                scope_confirmed=bool(rows),
                list_complete=roster_complete and len(rows) == len(roster),
                details_complete=bool(rows) and all(row.complete for row in rows),
                listed_count=len(rows),
            )
    complete = all(
        day.list_complete and day.details_complete for day in evidence.values()
    )
    return Section(
        "complete" if complete and results else "partial",
        tuple(results),
        tuple(evidence.values()),
    )


def journal_day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def select_journal_date(page: "Page", target: date, timeout: Callable[[], int]) -> bool:
    journal = page.locator(JOURNAL)
    dates = parse_qs(urlsplit(page.url).query, keep_blank_values=True).get("date")
    if dates is None:
        current = journal_day(journal.get_attribute("data-datetime", timeout=timeout()))
    elif len(dates) == 1:
        current = journal_day(dates[0])
    else:
        return False
    if current is None:
        return False
    diff = (target - current).days
    if abs(diff) > 31:
        return False
    if not diff:
        return wait_for_journal_date(page, target, timeout)
    arrow = ".journal458-calendar-next" if diff > 0 else ".journal458-calendar-prev"
    step = timedelta(days=1 if diff > 0 else -1)
    for _ in range(abs(diff)):
        control = page.locator(f"{arrow}:visible")
        if control.count() != 1:
            return False
        control.click(timeout=timeout())
        current += step
        if not wait_for_journal_date(page, current, timeout):
            return False
    return True


def wait_for_journal_date(page: "Page", day: date, timeout: Callable[[], int]) -> bool:
    try:
        page.wait_for_function(
            JOURNAL_DATE_JS,
            arg={
                "date": day.isoformat(),
                "day": day.day,
                "month": MONTHS_GENITIVE[day.month - 1],
            },
            timeout=timeout(),
        )
    except PlaywrightTimeout:
        return False
    return True


def open_calendar_view(page: "Page", timeout: Callable[[], int]) -> bool:
    list_view = page.locator(f"{JOURNAL}.view-list:visible")
    if not list_view.count():
        return True
    calendar_view = page.locator(".btn-view-journal:visible")
    if calendar_view.count() != 1:
        return False
    try:
        calendar_view.click(timeout=min(timeout(), 5_000))
        list_view.wait_for(state="hidden", timeout=min(timeout(), 5_000))
    except PlaywrightTimeout:
        return False
    return page.locator(".btn-view-journal.active:visible").count() == 1


def visit_time(value: str | None, target: date) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value or "")
    except ValueError:
        return None
    moment = (
        moment.astimezone(MOSCOW) if moment.tzinfo else moment.replace(tzinfo=MOSCOW)
    )
    return moment if target == moment.date() else None


def detail_fields(data: dict) -> tuple[tuple[ServiceLine, ...], int | None, int | None]:
    lines = []
    costs = []
    discounts = []
    for row in data["lines"]:
        name = label(row["name"])
        if not name or name.casefold() in {"выберите услугу", "услуга"}:
            continue
        price = money(row["price"])
        discount = money(row["discount"])
        cost = money(row["cost"])
        lines.append(
            ServiceLine(name, identifier(row["id"]), price, discount, amount_minor=cost)
        )
        costs.append(cost)
        discounts.append(discount)
    amount = (
        sum(cost for cost in costs if cost is not None)
        if costs and None not in costs
        else None
    )
    discount_total = (
        sum(d for d in discounts if d is not None)
        if discounts and None not in discounts
        else None
    )
    return tuple(lines), amount, discount_total


def detail_for_record(
    page: "Page", record_id: str, timeout: Callable[[], int]
) -> dict | None:
    target = page.locator(
        f'{RECORD}[data-record-id="{record_id}"]:has(.journal458-record-service):visible'
    )
    window = page.locator(f"{DIALOG}:visible")
    if window.count() or target.count() != 1:
        return None
    labels = target.locator(
        f":scope .journal458-record-service:visible"
        f":not(:scope {RECORD} .journal458-record-service)"
    )
    if not labels.count():
        return None
    try:
        labels.first.click(timeout=min(timeout(), 5_000))
        window.wait_for(state="visible", timeout=min(timeout(), 5_000))
    except PlaywrightTimeout:
        return None
    try:
        owner = window.locator(f'.sms-status[data-record-id="{record_id}"]:visible')
        try:
            owner.wait_for(state="visible", timeout=min(timeout(), 3_000))
        except PlaywrightTimeout:
            return None
        return window.evaluate(DETAIL_JS, record_id, timeout=timeout())
    finally:
        close = window.locator("button.bootbox-close-button.close:visible")
        if close.count() != 1:
            raise BrowserTemporaryError("page_unavailable")
        close.click(timeout=timeout())
        window.wait_for(state="hidden", timeout=timeout())


def visits(
    page: "Page",
    project_id: str,
    start: date,
    end: date,
    timeout: Callable[[], int],
    *,
    max_visits: int | None = None,
    on_detail_time: Callable[[float], None] | None = None,
) -> Section[VisitObservation]:
    results = []
    evidence = []
    root = page.locator(JOURNAL)
    if root.get_attribute(
        "data-company", timeout=timeout()
    ) != project_id or not open_calendar_view(page, timeout):
        return Section(
            "partial",
            evidence=tuple(
                DayEvidence(day, scope_confirmed=False)
                for day in calendar_dates(start, end)
            ),
        )
    for day in calendar_dates(start, end):
        if (
            root.get_attribute("data-company", timeout=timeout()) != project_id
            or not select_journal_date(page, day, timeout)
            or root.get_attribute("data-company", timeout=timeout()) != project_id
        ):
            evidence.append(DayEvidence(day, scope_confirmed=False))
            continue
        cards = page.locator(f"{JOURNAL} {RECORD}:visible").evaluate_all(CARD_JS)
        candidate_visits = [card for card in cards if card["hasService"]]
        explicit_empty = not cards and has_empty_message(
            page, JOURNAL, r"нет записей|записей нет|на этот день нет записей"
        )
        if not candidate_visits:
            evidence.append(
                DayEvidence(
                    day,
                    scope_confirmed=True,
                    list_complete=False,
                    cancellations_covered=False,
                    listed_count=0 if explicit_empty else None,
                )
            )
            continue
        observed = []
        for card in candidate_visits:
            if max_visits is not None and len(results) + len(observed) >= max_visits:
                break
            record_id = identifier(card["id"])
            employee_id = identifier(card["employee"])
            if employee_id != identifier(card["columnEmployee"]):
                employee_id = None
            starts_at = visit_time(card["startsAt"], day)
            if starts_at is None:
                continue
            duration = card["duration"] or ""
            ends_at = (
                starts_at + timedelta(minutes=int(duration))
                if re.fullmatch(r"[1-9][0-9]{0,2}", duration)
                else None
            )
            detail = None
            if record_id:
                started = monotonic()
                detail = detail_for_record(page, record_id, timeout)
                if on_detail_time:
                    on_detail_time(monotonic() - started)
            status = "unknown"
            amount = discount = None
            lines = ()
            services_complete = False
            if detail:
                if len(detail["statuses"]) == 1:
                    status = normalize_visit_status(detail["statuses"][0])
                lines, amount, discount = detail_fields(detail)
                services_complete = (
                    detail["servicesReady"]
                    and detail["rowCount"] == len(lines) > 0
                    and all(line.external_id for line in lines)
                )
                if not services_complete:
                    amount = discount = None
            observed.append(
                VisitObservation(
                    record_id,
                    employee_id,
                    starts_at,
                    ends_at,
                    status,
                    lines,
                    amount,
                    discount,
                    services_complete=services_complete,
                    status_observed=status != "unknown",
                )
            )
        every_card_read = (
            len(observed) == len(candidate_visits)
            and all(
                visit.external_id and visit.employee_external_id for visit in observed
            )
            and len({visit.external_id for visit in observed}) == len(observed)
        )
        evidence.append(
            DayEvidence(
                day,
                scope_confirmed=True,
                list_complete=False,
                details_complete=every_card_read
                and all(visit.services_complete for visit in observed),
                statuses_complete=every_card_read
                and all(visit.status_observed for visit in observed),
                cancellations_covered=False,
                listed_count=len(candidate_visits),
            )
        )
        results.extend(observed)

    # Calendar cards do not establish coverage of deleted or hidden cancelled records.
    id_counts = Counter(record.external_id for record in results if record.external_id)
    rows = tuple(
        replace(record, external_id=None)
        if id_counts[record.external_id] > 1
        else record
        for record in results
    )
    ambiguous_days = {
        record.starts_at.date()
        for record in results
        if id_counts[record.external_id] > 1
    }
    observations = tuple(
        replace(day, details_complete=False, statuses_complete=False)
        if day.day in ambiguous_days
        else day
        for day in evidence
    )
    return Section("partial", rows, observations)
