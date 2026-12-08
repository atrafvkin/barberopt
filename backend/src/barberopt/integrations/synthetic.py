"""A deterministic source containing only synthetic operational data."""

from datetime import datetime
from zoneinfo import ZoneInfo

from barberopt.integrations.contracts import (
    SourceBranch,
    SourceEmployee,
    SourceService,
    SourceShift,
    SourceSnapshot,
)


class SyntheticSource:
    def __init__(self, timezone: str):
        self.timezone = ZoneInfo(timezone)

    def fetch_snapshot(self) -> SourceSnapshot:
        return SourceSnapshot(
            branches=(
                SourceBranch("branch-1", "demo-1", "Демо филиал 1"),
                SourceBranch("branch-2", "demo-2", "Демо филиал 2"),
            ),
            employees=(
                SourceEmployee("employee-1", "Демо Мастер", ("branch-1", "branch-2")),
            ),
            services=(
                SourceService("service-1", "Стрижка", "haircut"),
                SourceService("service-2", "Камуфляж головы", "head_camouflage"),
                SourceService("service-3", "Камуфляж бороды", "beard_camouflage"),
            ),
            shifts=(
                SourceShift(
                    "shift-1",
                    "branch-1",
                    "employee-1",
                    datetime(2030, 1, 7, 9, tzinfo=self.timezone),
                    datetime(2030, 1, 7, 17, tzinfo=self.timezone),
                ),
                SourceShift(
                    "shift-2",
                    "branch-2",
                    "employee-1",
                    datetime(2030, 1, 8, 10, tzinfo=self.timezone),
                    datetime(2030, 1, 8, 18, tzinfo=self.timezone),
                ),
            ),
        )
