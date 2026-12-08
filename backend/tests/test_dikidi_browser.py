import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date
from pathlib import Path

import pytest

from barberopt.integrations.dikidi_browser import (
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
    assert [row.services_complete for row in result.rows] == [True, False]
    assert "synthetic-private" not in json.dumps(asdict(result), default=str)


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
    assert read.visits(local_page, "91", DAY, DAY, lambda: 300).state == "partial"
    local_page.locator(".journal458-calendar-date").evaluate(
        "node => node.textContent = 'Вт, 08 декабря'"
    )
    result = read.visits(local_page, "91", DAY, DAY, lambda: 3_000)
    assert result.state == "complete" and not result.rows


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
    print(json.dumps(asdict(result.metrics)))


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
    cli.manual_login("91", tmp_path, 5)
    assert "авторизация для пилотного графика подтверждена" in capsys.readouterr().out
