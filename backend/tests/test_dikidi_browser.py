import json
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date
from pathlib import Path

import pytest

from barberopt.integrations.dikidi_browser import (
    BrowserAuthRequired,
    BrowserTemporaryError,
    BrowserWorkerError,
    read,
    worker,
)
from barberopt.integrations.dikidi_browser.session import (
    ORIGIN,
    company_url,
    locked_profile,
    matches_company,
    open_browser,
)

DAY = date(2026, 12, 8)


def test_profile_is_exclusive_and_refuses_existing_unmarked_directories(tmp_path):
    profile = tmp_path / "new"
    with locked_profile(profile):
        assert profile.stat().st_mode & 0o777 == 0o700
        with (
            pytest.raises(BrowserTemporaryError, match="profile_busy"),
            locked_profile(profile),
        ):
            pytest.fail("profile was locked twice")
    with locked_profile(profile):
        assert profile.is_dir()

    other = tmp_path / "existing"
    other.mkdir(mode=0o700)
    (other / "unrelated-file").touch()
    with (
        pytest.raises(BrowserWorkerError, match="invalid_profile"),
        locked_profile(other),
    ):
        pytest.fail("a foreign profile was reused")

    repository = tmp_path / "repo"
    (repository / ".git").mkdir(parents=True)
    with (
        pytest.raises(BrowserWorkerError, match="invalid_profile"),
        locked_profile(repository / "profile"),
    ):
        pytest.fail("browser profile was created inside a repository")


def test_profile_lock_applies_to_a_separate_process(tmp_path):
    profile = tmp_path / "separate-process"
    attempt = """
from pathlib import Path
import sys
from barberopt.integrations.dikidi_browser.session import BrowserWorkerError, locked_profile

try:
    with locked_profile(Path(sys.argv[1])):
        sys.exit(3)
except BrowserWorkerError as error:
    print(error.code)
"""
    with locked_profile(profile):
        child = subprocess.run(
            [sys.executable, "-c", attempt, str(profile)],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
    assert child.stdout.strip() == "profile_busy"
    assert not child.stderr


def test_navigation_is_scoped_to_exact_project_and_owner_section():
    url = company_url("schedule", "91")
    assert matches_company(url, "schedule", "91")
    assert not matches_company(
        url.replace("company=91", "company=92"), "schedule", "91"
    )
    assert not matches_company(url + "&company=92", "schedule", "91")
    assert not matches_company(
        url.replace("dikidi.ru", "dikidi.ru.example"), "schedule", "91"
    )
    with pytest.raises(BrowserWorkerError, match="invalid_request"):
        company_url("schedule", "91&company=92")


def test_schedule_requires_time_pairs_and_explicit_empty_days():
    pair = read.schedule_day(
        "11",
        DAY,
        {
            "working": True,
            "off": False,
            "starts": ["9:30", "14:00"],
            "ends": ["12:00", "24:00"],
        },
    )
    assert pair.complete and len(pair.intervals) == 2
    assert pair.intervals[0].starts_at.isoformat() == "2026-12-08T09:30:00+03:00"
    assert pair.intervals[1].ends_at.isoformat() == "2026-12-09T00:00:00+03:00"
    broken = read.schedule_day(
        "11",
        DAY,
        {"working": True, "off": False, "starts": ["9:30", "14:00"], "ends": ["12:00"]},
    )
    assert not broken.complete and not broken.intervals
    empty_cell = read.schedule_day("11", DAY, {"working": False, "off": False})
    assert not empty_cell.complete and not empty_cell.day_off
    explicit = read.schedule_day("11", DAY, {"working": False, "off": True})
    assert explicit.complete and explicit.day_off
    conflicting = read.schedule_day(
        "11",
        DAY,
        {"working": False, "off": True, "starts": ["9:30"], "ends": ["16:00"]},
    )
    overlap = read.schedule_day(
        "11",
        DAY,
        {
            "working": True,
            "off": False,
            "starts": ["9:30", "10:00"],
            "ends": ["11:00", "17:00"],
        },
    )
    assert not conflicting.complete and not conflicting.day_off
    assert not overlap.complete and not overlap.intervals


@pytest.fixture
def browser_binary(monkeypatch) -> None:
    from playwright.sync_api import sync_playwright

    executable = os.environ.get("BARBEROPT_DIKIDI_BROWSER_EXECUTABLE")
    if not executable:
        platform_chrome = Path(
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        )
        if platform_chrome.is_file():
            monkeypatch.setenv(
                "BARBEROPT_DIKIDI_BROWSER_EXECUTABLE", str(platform_chrome)
            )
        else:
            with sync_playwright() as playwright:
                if not Path(playwright.chromium.executable_path).is_file():
                    pytest.skip(
                        "install Chromium or set BARBEROPT_DIKIDI_BROWSER_EXECUTABLE"
                    )


@pytest.fixture
def local_page(tmp_path, browser_binary) -> Iterator:
    with open_browser(
        tmp_path / "isolated-profile", headless=True, timeout_ms=10_000
    ) as context:
        context.route("**/*", lambda route: route.abort())
        yield context.pages[0] if context.pages else context.new_page()


SCHEDULE_HTML = """
    <div class="sch_frame">
      <span class="sch_months--val">Декабрь 2026</span>
      <div class="sch_filter">
        <select hidden multiple>
          <option value="item master 101" selected>Одинаковое имя</option>
          <option value="item master 102" selected>Одинаковое имя</option>
        </select>
        <button class="dropdown-toggle" aria-expanded="false">фильтр</button>
        <ul class="dropdown-menu inner" style="display:none">
          <li><div class="option-group" data-value="all">все</div></li>
          <li><div class="option-item" data-value="item master 101">одинаковое имя</div></li>
          <li><div class="option-item" data-value="item master 102">одинаковое имя</div></li>
        </ul>
      </div>
      <div id="headers"></div><div class="sch_sheet"></div>
    </div>
    <script>
      const ids = ['101', '102'];
      const button = document.querySelector('.dropdown-toggle');
      const menu = document.querySelector('.inner');
      const header = document.querySelector('#headers');
      const sheet = document.querySelector('.sch_sheet');
      const options = [...document.querySelectorAll('option')];
      const dates = Array.from({length: 31}, (_, i) => i + 1);
      const draw = active => {
        sheet.replaceChildren();
        for (const id of active) {
          const row = document.createElement('div');
          row.className = 'sch_sheet--row';
          for (const d of dates) {
            const cell = document.createElement('div');
            cell.className = 'sch_sheet--cell';
            cell.innerHTML = '<div class="sch_sheet--bar"></div>';
            if (d === 8) {
              cell.classList.add('sch_sheet--cell-working');
              const start = id === '101' ? '09:00' : '11:30';
              cell.innerHTML += '<div class="sch_sheet--work_from">' + start +
                '</div><div class="sch_sheet--work_to">16:00</div>';
            }
            row.append(cell);
          }
          sheet.append(row);
        }
      };
      for (const d of dates) {
        const node = document.createElement('span');
        node.className = 'sch_day--number';
        node.innerText = String(d);
        header.append(node);
      }
      button.onclick = () => {
        const open = button.getAttribute('aria-expanded') === 'true';
        button.setAttribute('aria-expanded', String(!open));
        menu.style.display = open ? 'none' : 'block';
      };
      menu.onclick = event => {
        const value = event.target.getAttribute('data-value');
        if (value) {
          options.forEach(option => option.selected = value === 'all' || value === option.value);
          button.click();
          const active = options.filter(option => option.selected)
            .map(option => option.value.split(' ').at(-1));
          setTimeout(() => draw(active), 60);
        }
      };
      draw(ids);
    </script>
    """


def test_filter_binds_calendar_to_checked_numeric_identity(local_page):
    local_page.set_content(SCHEDULE_HTML)
    result = read.schedule(local_page, DAY, DAY, lambda: 3_000)
    assert result.state == "complete"
    assert [
        (row.employee_external_id, row.intervals[0].starts_at.hour)
        for row in result.rows
    ] == [("101", 9), ("102", 11)]
    limited = read.schedule(local_page, DAY, DAY, lambda: 3_000, max_employees=1)
    assert limited.state == "partial" and len(limited.rows) == 1
    assert limited.evidence[0].scope_confirmed
    assert limited.evidence[0].list_complete is False


@pytest.mark.parametrize("redraw", [True, False])
def test_first_staff_filter_waits_for_replacement_of_the_last_old_row(
    local_page, redraw
):
    replace_grid = "setTimeout(() => draw(active), 500);" if redraw else ""
    early_filter = SCHEDULE_HTML.replace(
        "setTimeout(() => draw(active), 60);",
        "sheet.firstElementChild.hidden = true; " + replace_grid,
    )
    local_page.set_content(early_filter)
    result = read.schedule(local_page, DAY, DAY, lambda: 1_500, max_employees=1)
    assert result.state == "partial"
    if redraw:
        (day,) = result.rows
        assert day.employee_external_id == "101"
        assert day.intervals[0].starts_at.hour == 9
    else:
        assert not result.rows
        assert result.evidence[0].details_complete is False


def test_staff_switch_holds_previous_row_until_new_selection_is_rendered(local_page):
    stale = SCHEDULE_HTML.replace(
        "setTimeout(() => draw(active), 60);",
        "if (!active.includes('102')) setTimeout(() => draw(active), 60);",
    )
    local_page.set_content(stale)
    result = read.schedule(local_page, DAY, DAY, lambda: 450)
    assert result.state == "partial"
    assert [row.employee_external_id for row in result.rows] == ["101"]
    assert result.evidence[0].list_complete is False


def test_scheduled_rows_for_visible_filter_do_not_claim_other_staff(local_page):
    filtered = SCHEDULE_HTML.replace(
        '<div class="option-item" data-value="item master 102">',
        '<div class="option-item" data-value="item master 102" hidden>',
    )
    local_page.set_content(filtered)
    result = read.schedule(local_page, DAY, DAY, lambda: 3_000)
    assert result.state == "partial"
    assert [row.employee_external_id for row in result.rows] == ["101"]
    assert result.evidence[0].list_complete is False
    assert result.evidence[0].details_complete is True


@pytest.mark.parametrize("redraw", [True, False])
def test_month_transition_needs_new_calendar_rows(local_page, redraw):
    html = SCHEDULE_HTML.replace(
        '<span class="sch_months--val">Декабрь 2026</span>',
        '<button class="sch_months--prev">предыдущий</button>'
        '<span class="sch_months--val">Январь 2027</span>',
    ).replace(
        "const start = id === '101' ? '09:00' : '11:30';",
        "const start = window.calendarRedrawn ? (id === '101' ? '09:00' : '11:30') : '13:00';",
    )
    replacement = (
        "setTimeout(() => {window.calendarRedrawn = true; draw(ids);}, 150);"
        if redraw
        else ""
    )
    local_page.set_content(
        html
        + """
        <script>
            document.querySelector('.sch_months--prev').onclick = () => {
                document.querySelector('.sch_months--val').textContent = 'Декабрь 2026';
                """
        + replacement
        + """
            };
        </script>
        """
    )
    result = read.schedule(local_page, DAY, DAY, lambda: 3_000 if redraw else 400)
    if redraw:
        assert result.state == "complete"
        assert [row.intervals[0].starts_at.hour for row in result.rows] == [9, 11]
    else:
        assert result.state == "partial" and not result.rows


JOURNAL_HTML = """
    <div class="journal458" data-datetime="2026-12-08 00:00:00" data-company="91">
      <button class="journal458-calendar-prev">назад</button>
      <div class="journal458-calendar-date">Вт, 08 декабря</div>
      <div class="journal458-item" data-item-id="101">
        <div class="journal458-record" data-record-id="301" data-item-id="101"
             data-date="2026-12-08 09:00:00" data-duration="60">
          <span class="journal458-record-service">категория услуги</span>
          <span class="journal458-record-name">synthetic-private-name</span>
          <span class="journal458-record-phone">synthetic-private-phone</span>
        </div>
        <div class="journal458-record" data-record-id="302" data-item-id="101"
             data-date="2026-12-08 10:00:00" data-duration="40">
          <span class="journal458-record-service">категория услуги</span>
        </div>
      </div>
    </div>
    <div class="modal in journal-record" hidden>
      <button class="bootbox-close-button close">закрыть</button>
      <button data-client-status-id="1">Пришёл</button>
      <button data-client-status-id="2">Не пришёл</button>
      <div class="sms-status text-right" data-record-id="">индикатор</div>
      <div class="services clearfix">
        <div class="service-item" data-service-id="501">
          <div class="service-select"><span class="filter-option">сервис а</span></div>
          <div class="info-price"><input name="services[0][price]" value="300,75"></div>
          <div class="info-discount-sum"><input name="services[0][discount]" value="0"></div>
          <div class="info-cost"><input name="services[0][cost]" value="300,75"></div>
        </div>
      </div>
      <div class="services" hidden><div class="service-item">шаблон</div></div>
      <input name="client" value="synthetic-private-name">
    </div>
    <script>
      const modal = document.querySelector('.modal');
      const noShow = modal.querySelector('[data-client-status-id="2"]');
      for (const record of document.querySelectorAll('.journal458-record')) {
        record.onclick = () => {
          const recordId = record.getAttribute('data-record-id');
          const second = recordId === '302';
          modal.querySelector('.sms-status').setAttribute('data-record-id', recordId);
          noShow.classList.toggle('active', second);
          modal.querySelector('.unrecognized-service')?.remove();
          if (second) {
            const missing = document.createElement('div');
            missing.className = 'service-item unrecognized-service';
            missing.textContent = 'неизвестная позиция';
            modal.querySelector('.services').append(missing);
          }
          modal.hidden = false;
        };
      }
      modal.querySelector('.close').onclick = () => {modal.hidden = true;};
    </script>
    """


def test_visible_journal_uses_selected_status_and_omits_customer_fields(local_page):
    local_page.set_content(JOURNAL_HTML)
    result = read.visits(local_page, "91", DAY, DAY, lambda: 3_000)
    assert result.state == "partial"  # the calendar cannot confirm unseen cancellations
    assert [row.status for row in result.rows] == ["unknown", "no_show"]
    assert (
        result.rows[0].external_id == "301"
        and result.rows[0].employee_external_id == "101"
    )
    assert result.rows[0].amount_minor == 30_075
    assert result.rows[0].services[0].external_id == "501"
    assert result.rows[0].services[0].amount_minor == 30_075
    assert result.rows[0].services[0].quantity is None
    assert result.rows[0].services[0].price_basis is None
    assert [row.services_complete for row in result.rows] == [True, False]
    assert [row.status_observed for row in result.rows] == [False, True]
    assert result.rows[1].amount_minor is None
    evidence = result.evidence[0]
    assert evidence.scope_confirmed and evidence.listed_count == 2
    assert (
        evidence.list_complete
        is evidence.details_complete
        is evidence.statuses_complete
        is False
    )
    assert evidence.cancellations_covered is False
    assert "synthetic-private" not in json.dumps(asdict(result), default=str)


def test_multiple_service_labels_open_one_verified_journal_card(local_page):
    html = (
        JOURNAL_HTML.replace(
            '<span class="journal458-record-service">категория услуги</span>',
            """<div class="journal458-record" data-record-id="399" data-date="2026-12-08 09:00:00">
             <span class="journal458-record-service">чужая запись</span>
           </div>
           <span class="journal458-record-service" hidden>скрытый элемент</span>
           <span class="journal458-record-service">категория услуги</span>
           <span class="journal458-record-service">дополнительная услуга</span>""",
            1,
        )
        + """
    <script>
      const nested = document.querySelector('.journal458-record[data-record-id="399"]');
      nested.addEventListener('click', event => event.stopPropagation());
      const section = document.querySelector('.services.clearfix');
      const extra = section.querySelector('.service-item').cloneNode(true);
      extra.dataset.serviceId = '502';
      extra.querySelector('.filter-option').textContent = 'дополнительная услуга';
      section.append(extra);
    </script>
    """
    )
    local_page.set_content(html)
    result = read.visits(local_page, "91", DAY, DAY, lambda: 3_000, max_visits=1)
    (visit,) = result.rows
    assert visit.external_id == "301" and visit.services_complete is True
    assert [line.external_id for line in visit.services] == ["501", "502"]


def test_hidden_or_nested_service_labels_do_not_create_a_visit(local_page):
    html = (
        JOURNAL_HTML
        + """
    <script>
      const card = document.querySelector('.journal458-record[data-record-id="301"]');
      const wrapper = card.cloneNode(false);
      wrapper.dataset.recordId = '398';
      const placeholder = document.createElement('span');
      placeholder.className = 'journal458-record-service';
      placeholder.style.visibility = 'hidden';
      placeholder.textContent = 'скрытая метка';
      card.before(wrapper);
      wrapper.append(placeholder, card);
    </script>
    """
    )
    local_page.set_content(html)
    result = read.visits(local_page, "91", DAY, DAY, lambda: 3_000)
    assert [row.external_id for row in result.rows] == ["301", "302"]
    assert result.evidence[0].listed_count == 2
    assert result.rows[0].services_complete is True


def test_journal_arrival_proves_neither_work_nor_payment(local_page):
    selected = JOURNAL_HTML.replace(
        '<button data-client-status-id="1">Пришёл</button>',
        '<button class="active" data-client-status-id="1">Пришёл</button>',
    ).replace(
        "noShow.classList.toggle('active', second)", "noShow.classList.remove('active')"
    )
    local_page.set_content(selected)
    result = read.visits(local_page, "91", DAY, DAY, lambda: 3_000, max_visits=1)
    (visit,) = result.rows
    assert visit.status == "arrived" and visit.status_observed
    assert visit.services_fulfilled is None
    assert visit.services[0].fulfilled is None
    assert result.evidence[0].statuses_complete is False


@pytest.mark.parametrize(
    "arrival_attrs,no_show_attrs,expected",
    [
        ('class="active" aria-pressed="false"', "", "unknown"),
        ('aria-selected="true" aria-pressed="false"', 'aria-pressed="true"', "unknown"),
        ('class="active" aria-pressed="true"', 'aria-pressed="false"', "arrived"),
        ('aria-pressed="false"', 'aria-pressed="true"', "no_show"),
        ('aria-pressed="false"', "", "unknown"),
        ('class="active"', 'aria-pressed="true"', "unknown"),
    ],
)
def test_journal_rejects_conflicting_status_selection(
    local_page, arrival_attrs, no_show_attrs, expected
):
    html = JOURNAL_HTML.replace(
        '<button data-client-status-id="1">',
        f'<button data-client-status-id="1" {arrival_attrs}>',
    ).replace(
        '<button data-client-status-id="2">',
        f'<button data-client-status-id="2" {no_show_attrs}>',
    )
    local_page.set_content(html)
    result = read.visits(local_page, "91", DAY, DAY, lambda: 3_000, max_visits=1)
    (visit,) = result.rows
    assert visit.status == expected
    assert visit.status_observed is (expected != "unknown")
    assert visit.services_fulfilled is None


@pytest.mark.parametrize(
    "label, status",
    [
        ("Запланировано", "planned"),
        ("Подтверждено", "confirmed"),
        ("Отменено", "cancelled"),
    ],
)
def test_journal_explicit_source_states_remain_distinct(local_page, label, status):
    selected = JOURNAL_HTML.replace(
        '<button data-client-status-id="1">Пришёл</button>',
        f'<button aria-pressed="true" data-client-status-id="1">{label}</button>',
    ).replace(
        "noShow.classList.toggle('active', second)", "noShow.classList.remove('active')"
    )
    local_page.set_content(selected)
    result = read.visits(local_page, "91", DAY, DAY, lambda: 3_000)
    assert len(result.rows) == 2
    assert all(row.status_observed and row.status == status for row in result.rows)
    assert result.evidence[0].statuses_complete is True
    assert result.evidence[0].cancellations_covered is False


def test_journal_keeps_real_hidden_service_position_incomplete(local_page):
    hidden = JOURNAL_HTML.replace(
        '<div class="service-item">шаблон</div>',
        '<div class="service-item" data-service-id="502">проверочная услуга</div>',
    )
    local_page.set_content(hidden)
    result = read.visits(local_page, "91", DAY, DAY, lambda: 3_000, max_visits=1)
    (visit,) = result.rows
    assert len(visit.services) == 1 and visit.services[0].external_id == "501"
    assert visit.services_complete is False and visit.amount_minor is None


def test_journal_leaves_css_hidden_total_unobserved(local_page):
    html = (
        JOURNAL_HTML.replace(
            'name="services[0][cost]" value="300,75"',
            'name="services[0][cost]" value="777,99" style="visibility:hidden"',
        )
        + "<script>document.querySelector('[data-record-id=\"302\"]').remove();</script>"
    )
    local_page.set_content(html)
    result = read.visits(local_page, "91", DAY, DAY, lambda: 3_000)
    (visit,) = result.rows
    assert visit.services[0].price_minor == 30_075
    assert visit.services[0].amount_minor is None
    assert visit.amount_minor is None
    assert visit.services_complete is False
    assert result.evidence[0].details_complete is False


def test_journal_keeps_line_prices_costs_and_discounts_separate(local_page):
    html = (
        JOURNAL_HTML.replace('value="0"', 'value="30"', 1)
        .replace(
            'name="services[0][cost]" value="300,75"',
            'name="services[0][cost]" value="270,75"',
        )
        .replace(
            '</div>\n      <div class="services" hidden>',
            """<div class="service-item" data-service-id="502">
          <div class="service-select"><span class="filter-option">камуфляж головы</span></div>
          <div class="info-price"><input name="services[1][price]" value="100"></div>
          <div class="info-discount-sum"><input name="services[1][discount]" value="10"></div>
          <div class="info-cost"><input name="services[1][cost]" value="90"></div>
        </div></div>\n      <div class="services" hidden>""",
        )
    )
    local_page.set_content(html)
    result = read.visits(local_page, "91", DAY, DAY, lambda: 3_000, max_visits=1)
    (visit,) = result.rows
    assert visit.services_complete
    assert [line.price_minor for line in visit.services] == [30_075, 10_000]
    assert [line.amount_minor for line in visit.services] == [27_075, 9_000]
    assert visit.amount_minor == 36_075 and visit.discount_minor == 4_000
    assert all(line.fulfilled is None for line in visit.services)


def test_reader_reopens_calendar_using_standard_view_control(local_page):
    html = (
        JOURNAL_HTML.replace(
            'class="journal458"', 'class="journal458 view-list"', 1
        ).replace(
            '      <button class="journal458-calendar-prev">',
            '      <button class="btn-view-journal" type="button">календарь</button>\n'
            '      <button class="journal458-calendar-prev">',
        )
        + """
    <script>
      document.querySelector('.btn-view-journal').onclick = event => {
        document.querySelector('.journal458').classList.remove('view-list');
        event.target.classList.add('active');
      };
    </script>
    """
    )
    local_page.set_content(html)
    result = read.visits(local_page, "91", DAY, DAY, lambda: 3_000, max_visits=1)
    assert result.evidence[0].scope_confirmed and result.evidence[0].listed_count == 2
    assert len(result.rows) == 1
    assert local_page.locator(".btn-view-journal.active").count() == 1


def test_journal_does_not_read_another_branch(local_page):
    local_page.set_content(
        JOURNAL_HTML.replace('data-company="91"', 'data-company="92"')
    )
    result = read.visits(local_page, "91", DAY, DAY, lambda: 3_000)
    assert result.state == "partial" and not result.rows
    assert (
        not result.evidence[0].scope_confirmed
        and result.evidence[0].listed_count is None
    )


def test_journal_waits_for_current_day_cards_after_navigation(local_page):
    html = JOURNAL_HTML.replace("2026-12-08", "2026-12-09").replace(
        "Вт, 08 декабря", "Ср, 09 декабря"
    )
    html += """
      <script>
        document.querySelector('.journal458-calendar-prev').onclick = () => {
          history.replaceState(null, '', '?company=91&date=2026-12-08');
          document.querySelector('.journal458-calendar-date').textContent = 'Вт, 08 декабря';
          setTimeout(() => {
            for (const card of document.querySelectorAll('.journal458-record')) {
              card.dataset.date = card.dataset.date.replace('2026-12-09', '2026-12-08');
            }
          }, 120);
        };
      </script>
    """
    local_page.route(
        company_url("visits", "91"),
        lambda route: route.fulfill(
            status=200, content_type="text/html; charset=utf-8", body=html
        ),
    )
    local_page.goto(company_url("visits", "91"))
    period = read.visits(local_page, "91", DAY, DAY, lambda: 3_000)
    assert (
        local_page.locator(".journal458-calendar-date").inner_text() == "Вт, 08 декабря"
    )
    assert local_page.url.endswith("date=2026-12-08")
    assert [visit.starts_at.date() for visit in period.rows] == [DAY, DAY]
    assert (
        local_page.locator(read.JOURNAL)
        .get_attribute("data-datetime")
        .startswith("2026-12-09")
    )


def test_empty_journal_requires_visible_day_and_empty_message(local_page):
    local_page.set_content("""
      <div class="journal458" data-datetime="2026-12-08 00:00:00" data-company="91">
        <div class="journal458-calendar-date">Ср, 09 декабря</div>
        <p>На этот день нет записей</p>
      </div>
    """)
    wrong_day = read.visits(local_page, "91", DAY, DAY, lambda: 300)
    assert wrong_day.state == "partial" and wrong_day.evidence[0].listed_count is None
    local_page.locator(".journal458-calendar-date").evaluate(
        "node => node.textContent = 'Вт, 08 декабря'"
    )
    result = read.visits(local_page, "91", DAY, DAY, lambda: 3_000)
    assert result.state == "partial" and not result.rows
    assert result.evidence[0].listed_count == 0
    assert result.evidence[0].cancellations_covered is False


@pytest.mark.parametrize(
    "mode", ["append", "stale", "other_project", "foreign_table", "missing_label"]
)
def test_catalogue_expands_only_confirmed_rows_of_the_selected_project(
    local_page, mode
):
    html = """
      <header class="company-name">проверочная точка</header>
      <div class="company-services"><table class="company-services-table"><tbody>
        <tr id="501"><td class="value"><a>тестовая стрижка</a></td><td class="prices">200</td></tr>
        <tr class="more"><td><button type="button">Показать ещё</button></td></tr>
      </tbody></table></div>
      <script>
        const more = document.querySelector('.more');
        more.querySelector('button').onclick = () => {
          setTimeout(() => {
            if (MODE === 'other_project') history.replaceState(null, '', '?company=92');
            if (MODE !== 'stale') {
              const original = document.querySelector('tr[id="501"]');
              const duplicate = original.cloneNode(true);
              const newService = original.cloneNode(true);
              newService.id = '502';
              newService.querySelector('a').textContent = 'тестовый камуфляж';
              if (MODE === 'missing_label') original.querySelector('a').textContent = '';
              if (MODE === 'foreign_table') {
                const ownAdditional = original.cloneNode(true);
                ownAdditional.id = '503';
                more.before(ownAdditional);
                const foreign = document.createElement('table');
                foreign.className = 'company-services-table';
                foreign.dataset.company = '92';
                foreign.createTBody().append(newService);
                original.closest('table').after(foreign);
              } else if (MODE === 'missing_label') {
                more.before(newService);
              } else {
                more.before(duplicate, newService);
              }
            }
            more.remove();
          }, 120);
        };
      </script>
    """.replace("MODE", json.dumps(mode))
    url = company_url("services", "91")
    local_page.route(
        url,
        lambda route: route.fulfill(
            status=200, content_type="text/html; charset=utf-8", body=html
        ),
    )
    local_page.goto(url)
    result = read.services(local_page, "91", lambda: 1_000)
    if mode == "append":
        assert result.state == "complete"
        assert [row.external_id for row in result.rows] == ["501", "502"]
    else:
        assert result.state == "partial"
        assert [row.external_id for row in result.rows] == ["501"]


def test_collect_measured_returns_only_observed_fields(
    tmp_path, monkeypatch, browser_binary
):
    pages = {
        "/ru/owner/masters/": """
          <header class="company-name">проверочная точка</header>
          <div class="company-masters"><table><tbody>
            <tr id="master-101" data-category="7"><td class="username"><a>тестовый мастер</a></td></tr>
          </tbody></table></div>
        """,
        "/ru/owner/services/": """
          <div class="company-services"><table class="company-services-table"><tbody>
            <tr id="501"><td class="value"><a>сервис а</a></td><td class="prices">300,75 ₽</td></tr>
          </tbody></table></div>
        """,
        "/ru/owner/schedule/": SCHEDULE_HTML,
        "/ru/owner/journal/": JOURNAL_HTML,
    }

    @contextmanager
    def fixture_browser(profile_dir, *, headless, timeout_ms):
        with open_browser(
            profile_dir, headless=headless, timeout_ms=timeout_ms
        ) as context:

            def fixture_route(route):
                url = route.request.url
                target = url.removeprefix(ORIGIN).partition("?")[0]
                if url.startswith(ORIGIN + "/") and target in pages:
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body=pages[target],
                    )
                else:
                    route.abort()

            context.route("**/*", fixture_route)
            yield context

    monkeypatch.setattr(worker, "open_browser", fixture_browser)
    result = worker.collect_measured(
        project_id="91",
        profile_dir=tmp_path / "meter-profile",
        start_date=DAY,
        end_date=DAY,
        sections=("employees", "schedule", "services", "visits"),
        max_employees=2,
        max_visits=2,
    )
    assert (
        result.observation.branch
        and result.observation.branch.name == "проверочная точка"
    )
    assert result.observation.employees.state == "complete"
    assert result.observation.schedule.state == "complete"
    assert result.observation.services.rows[0].price_minor == 30_075
    assert len(result.observation.visits.rows) == 2
    assert "synthetic-private" not in repr(result.observation)
    assert result.metrics.launches == 1
    assert 0 < result.metrics.mean_tree_rss_bytes <= result.metrics.peak_tree_rss_bytes
    assert result.metrics.observation_bytes > 0
    assert result.metrics.browser_start_seconds > 0
    assert result.metrics.services_seconds > 0
    assert result.metrics.schedule_seconds > 0
    assert 0 < result.metrics.journal_cards_seconds <= result.metrics.journal_seconds


def test_collector_distinguishes_sign_in_challenge_revocation_and_recovery(local_page):
    target = company_url("schedule", "91")
    fixture = {"status": 401, "body": "<h1>доступ</h1>"}

    def respond(route):
        route.fulfill(content_type="text/html; charset=utf-8", **fixture)

    local_page.route(target, respond)
    for code, html, reason in (
        (401, "<h1>доступ</h1>", "unauthorized"),
        (
            200,
            '<h1>Вход</h1><input type="password" value="synthetic-secret">',
            "sign_in",
        ),
        (
            403,
            '<h1>Код подтверждения</h1><input autocomplete="one-time-code">',
            "challenge",
        ),
    ):
        fixture.update(status=code, body=html)
        with pytest.raises(BrowserAuthRequired) as failure:
            worker.open_section(local_page, "schedule", "91", lambda: 2_500)
        assert failure.value.reason == reason
        assert str(failure.value) == "auth_required"
    fixture.update(status=403, body="<h1>Доступ ограничен</h1>")
    with pytest.raises(BrowserWorkerError, match="^access_denied$"):
        worker.open_section(local_page, "schedule", "91", lambda: 2_500)
    fixture.update(status=200, body=SCHEDULE_HTML)
    assert worker.open_section(local_page, "schedule", "91", lambda: 2_500)


def test_manual_login_wait_checks_browser_before_using_navigation_url(
    tmp_path, monkeypatch, capsys
):
    from barberopt.integrations.dikidi_browser import __main__ as cli

    class FakeTab:
        url = f"{ORIGIN}/ru/login/"

        def goto(self, url, *, wait_until):
            assert url == company_url("schedule", "91")

        def bring_to_front(self):
            pass

        def locator(self, selector):
            assert selector == ".sch_frame"
            return self

        def is_visible(self):
            self.url = company_url("schedule", "91")
            return True

    class FakeContext:
        pages = (FakeTab(),)

    @contextmanager
    def fixture_browser(profile_dir, *, headless, timeout_ms):
        assert not headless
        yield FakeContext()

    monkeypatch.setattr(cli, "open_browser", fixture_browser)
    monkeypatch.setattr(cli, "auth_reason", lambda tab: None)
    cli.manual_login("91", tmp_path, 5)
    assert "авторизация для пилотного графика подтверждена" in capsys.readouterr().out
