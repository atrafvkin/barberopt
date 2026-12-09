"""Read-only Chromium collector for the configured DIKIDI project."""

import json
from collections.abc import Callable, Collection
from dataclasses import asdict, dataclass, replace
from datetime import date
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING

from barberopt.integrations.dikidi_data.contracts import (
    BranchObservation,
    Observation,
    Section,
)

from . import read
from .metrics import BrowserMeter, BrowserMetrics
from .session import (
    SECTION_LANDMARKS,
    BrowserAuthRequired,
    BrowserTemporaryError,
    BrowserWorkerError,
    auth_reason,
    company_url,
    is_access_denied,
    matches_company,
    open_browser,
)

if TYPE_CHECKING:
    from playwright.sync_api import Page


@dataclass(frozen=True, slots=True)
class BrowserResult:
    observation: Observation
    metrics: BrowserMetrics


def open_section(
    page: "Page",
    section: str,
    project_id: str,
    timeout: Callable[[], int],
) -> bool:
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    response = page.goto(
        company_url(section, project_id),
        wait_until="domcontentloaded",
        timeout=timeout(),
    )
    reason = auth_reason(page)
    if reason or (response and response.status == 401):
        raise BrowserAuthRequired(reason or "unauthorized")
    if response and response.status in {408, 429, 500, 502, 503, 504}:
        raise BrowserTemporaryError("page_unavailable")
    if (response and response.status in {403, 404}) or is_access_denied(page):
        raise BrowserWorkerError("access_denied")
    if not matches_company(page.url, section, project_id):
        raise BrowserWorkerError("access_denied")
    try:
        page.locator(SECTION_LANDMARKS[section]).wait_for(
            state="visible", timeout=timeout()
        )
    except PlaywrightTimeout:
        if reason := auth_reason(page):
            raise BrowserAuthRequired(reason) from None
        if not matches_company(page.url, section, project_id) or is_access_denied(page):
            raise BrowserWorkerError("access_denied") from None
        return False

    if reason := auth_reason(page):
        raise BrowserAuthRequired(reason)
    if not matches_company(page.url, section, project_id) or is_access_denied(page):
        raise BrowserWorkerError("access_denied")
    return True


def collect_measured(
    *,
    project_id: str,
    start_date: date,
    end_date: date,
    sections: Collection[str],
    profile_dir: Path,
    deadline_seconds: int = 180,
    max_employees: int | None = None,
    max_visits: int | None = None,
) -> BrowserResult:
    """Collect declared sections in one isolated Chromium process."""

    if (
        not isinstance(start_date, date)
        or not isinstance(end_date, date)
        or not 0 <= (end_date - start_date).days <= 30
        or not sections
        or not set(sections) <= SECTION_LANDMARKS.keys()
        or not 5 <= deadline_seconds <= 600
        or (max_employees is not None and not 1 <= max_employees <= 200)
        or (max_visits is not None and not 1 <= max_visits <= 200)
    ):
        raise BrowserWorkerError("invalid_request")
    company_url("schedule", project_id)

    deadline = monotonic() + deadline_seconds

    def timeout() -> int:
        remaining = int((deadline - monotonic()) * 1_000)
        if remaining <= 0:
            raise BrowserTemporaryError("timeout")
        return min(remaining, 15_000)

    values: dict[str, Section] = {}
    elapsed: dict[str, float] = {}
    detail_times: list[float] = []
    branch = None
    opened = False
    launching_at = monotonic()
    with (
        BrowserMeter() as meter,
        open_browser(Path(profile_dir), headless=True, timeout_ms=timeout()) as context,
    ):
        browser_start = monotonic() - launching_at
        page = context.pages[0] if context.pages else context.new_page()
        for section in ("employees", "services", "schedule", "visits"):
            if section not in sections:
                continue
            section_start = monotonic()
            if not open_section(page, section, project_id, timeout):
                values[section] = Section("partial")
                elapsed[section] = monotonic() - section_start
                continue
            opened = True
            if branch is None:
                marker = page.locator(".company-name:visible").first
                if marker.count() and (
                    name := read.label(marker.inner_text(timeout=timeout()))
                ):
                    branch = BranchObservation(name)
            if section == "employees":
                values[section] = read.employees(page)
            elif section == "services":
                values[section] = read.services(page, project_id, timeout)
            elif section == "schedule":
                values[section] = read.schedule(
                    page, start_date, end_date, timeout, max_employees=max_employees
                )
            else:
                values[section] = read.visits(
                    page,
                    project_id,
                    start_date,
                    end_date,
                    timeout,
                    max_visits=max_visits,
                    on_detail_time=detail_times.append,
                )
            elapsed[section] = monotonic() - section_start
    if not opened:
        raise BrowserWorkerError("layout_changed")

    observation = Observation(
        project_id=project_id,
        start_date=start_date,
        end_date=end_date,
        branch=branch,
        **values,
    )
    observation_size = len(
        json.dumps(
            asdict(observation), default=str, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    )
    metrics = replace(
        meter.result(1, observation_size),
        browser_start_seconds=round(browser_start, 2),
        employees_seconds=round(elapsed.get("employees", 0), 2),
        services_seconds=round(elapsed.get("services", 0), 2),
        schedule_seconds=round(elapsed.get("schedule", 0), 2),
        journal_seconds=round(elapsed.get("visits", 0), 2),
        journal_cards_seconds=round(sum(detail_times), 2),
    )
    return BrowserResult(observation, metrics)


def collect(
    *,
    project_id: str,
    start_date: date,
    end_date: date,
    sections: Collection[str],
    profile_dir: Path,
) -> Observation:
    return collect_measured(
        project_id=project_id,
        start_date=start_date,
        end_date=end_date,
        sections=sections,
        profile_dir=profile_dir,
    ).observation
