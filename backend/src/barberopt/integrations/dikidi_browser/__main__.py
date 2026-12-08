import argparse
import json
import re
import sys
import time
from collections import Counter
from dataclasses import asdict
from datetime import date
from pathlib import Path

from .session import (
    SECTION_LANDMARKS,
    BrowserAuthRequired,
    BrowserWorkerError,
    auth_reason,
    company_url,
    matches_company,
    open_browser,
)
from .worker import collect_measured


def manual_login(project_id: str, profile_dir: Path, wait_seconds: int) -> None:
    url = company_url("schedule", project_id)
    with open_browser(profile_dir, headless=False, timeout_ms=20_000) as context:
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(url, wait_until="domcontentloaded")
        page.bring_to_front()

        deadline = time.monotonic() + wait_seconds
        prompted = False
        while time.monotonic() < deadline:
            pages = context.pages
            if not pages:
                break
            for tab in pages:
                # The locator makes a browser round trip so navigation events
                # update the URL before we use it to check the selected branch.
                if (
                    tab.locator(SECTION_LANDMARKS["schedule"]).is_visible()
                    and matches_company(tab.url, "schedule", project_id)
                    and auth_reason(tab) is None
                ):
                    print("авторизация для пилотного графика подтверждена.", flush=True)
                    return
            if not prompted:
                print(
                    "открылось отдельное окно chromium. выполните вход в DIKIDI вручную "
                    "и откройте график пилотного филиала в этом окне.",
                    flush=True,
                )
                prompted = True
            time.sleep(0.5)
        raise BrowserAuthRequired()


def smoke(options: argparse.Namespace) -> None:
    result = collect_measured(
        project_id=options.project_id,
        start_date=options.start_date,
        end_date=options.end_date,
        sections=options.sections,
        profile_dir=options.profile_dir,
        max_employees=options.max_employees,
        max_visits=options.max_visits,
    )
    observation = result.observation
    sections = {}
    for name in options.sections:
        section = getattr(observation, name)
        evidence = section.evidence
        sections[name] = {
            "state": section.state,
            "rows": len(section.rows),
            "scoped_days": sum(day.scope_confirmed for day in evidence),
            "complete_list_days": sum(day.list_complete is True for day in evidence),
            "complete_detail_days": sum(
                day.details_complete is True for day in evidence
            ),
            "complete_status_days": sum(
                day.statuses_complete is True for day in evidence
            ),
            "cancellation_coverage_days": sum(
                day.cancellations_covered is True for day in evidence
            ),
        }
    print(
        json.dumps(
            {
                "sections": sections,
                "work_intervals": sum(
                    len(day.intervals) for day in observation.schedule.rows
                ),
                "unknown_schedule_days": sum(
                    not day.complete for day in observation.schedule.rows
                ),
                "explicit_days_off": sum(
                    day.day_off for day in observation.schedule.rows
                ),
                "visit_statuses": dict(
                    Counter(visit.status for visit in observation.visits.rows)
                ),
                "visits_with_employee_id": sum(
                    bool(visit.employee_external_id)
                    for visit in observation.visits.rows
                ),
                "visits_with_service_lines": sum(
                    bool(visit.services) for visit in observation.visits.rows
                ),
                "visits_with_complete_composition": sum(
                    visit.services_complete is True for visit in observation.visits.rows
                ),
                "visits_with_explicit_status": sum(
                    visit.status_observed is True for visit in observation.visits.rows
                ),
                "visits_with_proven_fulfillment": sum(
                    visit.services_fulfilled is True
                    for visit in observation.visits.rows
                ),
                "visits_with_quoted_amount": sum(
                    visit.amount_minor is not None for visit in observation.visits.rows
                ),
                "visits_with_multiple_service_lines": sum(
                    len(visit.services) > 1 for visit in observation.visits.rows
                ),
                "catalog_camouflage_rows": sum(
                    bool(
                        re.match(
                            r"^камуфляж (?:головы|бороды)\b",
                            service.name,
                            re.IGNORECASE,
                        )
                    )
                    for service in observation.services.rows
                ),
                "metrics": asdict(result.metrics),
            },
            ensure_ascii=False,
        )
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="браузерный модуль DIKIDI")
    commands = parser.add_subparsers(dest="command", required=True)
    login = commands.add_parser("login", help="войти в DIKIDI вручную в отдельном окне")
    login.add_argument(
        "--wait-seconds", type=int, default=300, choices=range(5, 901), metavar="5–900"
    )
    check = commands.add_parser("smoke", help="проверить чтение минимальной выборки")
    check.add_argument("--start-date", type=date.fromisoformat, required=True)
    check.add_argument("--end-date", type=date.fromisoformat, required=True)
    check.add_argument(
        "--sections",
        nargs="+",
        choices=tuple(SECTION_LANDMARKS),
        default=list(SECTION_LANDMARKS),
    )
    check.add_argument("--max-employees", type=int, default=3)
    check.add_argument("--max-visits", type=int, default=2)
    for command in (login, check):
        command.add_argument("--project-id", required=True)
        command.add_argument("--profile-dir", type=Path, required=True)
    options = parser.parse_args()
    try:
        if options.command == "login":
            manual_login(options.project_id, options.profile_dir, options.wait_seconds)
        else:
            smoke(options)
        return 0
    except BrowserWorkerError as error:
        print(error.code, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
