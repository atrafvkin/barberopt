"""Data accepted from a source, independently of its transport."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol


@dataclass(frozen=True, slots=True)
class SourceBranch:
    external_id: str
    code: str
    name: str


@dataclass(frozen=True, slots=True)
class SourceEmployee:
    external_id: str
    name: str
    branch_external_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SourceService:
    external_id: str
    name: str
    category: str


@dataclass(frozen=True, slots=True)
class SourceShift:
    external_id: str
    branch_external_id: str
    employee_external_id: str
    starts_at: datetime
    ends_at: datetime


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    branches: tuple[SourceBranch, ...]
    employees: tuple[SourceEmployee, ...]
    services: tuple[SourceService, ...]
    shifts: tuple[SourceShift, ...]

    @property
    def is_empty(self) -> bool:
        return not any((self.branches, self.employees, self.services, self.shifts))


class SourceReadError(Exception):
    """The adapter could not obtain a snapshot."""


class InvalidSnapshot(ValueError):
    """The supplied records lack required values or relationships."""


class SnapshotSource(Protocol):
    def fetch_snapshot(self) -> SourceSnapshot:
        """Return one snapshot or raise SourceReadError if obtaining it failed."""
        ...


def _text(value: str, limit: int) -> str:
    if not isinstance(value, str):
        raise InvalidSnapshot("expected text")
    value = value.strip()
    if not value or len(value) > limit or any(ord(char) < 32 for char in value):
        raise InvalidSnapshot("invalid text")
    return value


def _code(value: str) -> str:
    value = _text(value, 40).lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", value):
        raise InvalidSnapshot("invalid code")
    return value


def _keys(values: tuple[str, ...]) -> set[str]:
    keys = set(values)
    if len(keys) != len(values):
        raise InvalidSnapshot("duplicate identifier")
    return keys


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise InvalidSnapshot("shift time requires an offset")
    return value.astimezone(UTC)


def normalize_snapshot(snapshot: SourceSnapshot) -> SourceSnapshot:
    branches = tuple(
        SourceBranch(
            _text(branch.external_id, 160), _code(branch.code), _text(branch.name, 160)
        )
        for branch in snapshot.branches
    )
    branch_keys = _keys(tuple(branch.external_id for branch in branches))
    _keys(tuple(branch.code for branch in branches))

    employees = tuple(
        SourceEmployee(
            _text(employee.external_id, 160),
            _text(employee.name, 160),
            tuple(sorted(_text(key, 160) for key in employee.branch_external_ids)),
        )
        for employee in snapshot.employees
    )
    _keys(tuple(employee.external_id for employee in employees))
    memberships = {
        employee.external_id: _keys(employee.branch_external_ids)
        for employee in employees
    }
    if any(not assigned <= branch_keys for assigned in memberships.values()):
        raise InvalidSnapshot("employee references an unknown branch")

    services = tuple(
        SourceService(
            _text(service.external_id, 160),
            _text(service.name, 160),
            _code(service.category),
        )
        for service in snapshot.services
    )
    _keys(tuple(service.external_id for service in services))

    shifts = tuple(
        SourceShift(
            _text(shift.external_id, 160),
            _text(shift.branch_external_id, 160),
            _text(shift.employee_external_id, 160),
            _utc(shift.starts_at),
            _utc(shift.ends_at),
        )
        for shift in snapshot.shifts
    )
    _keys(tuple(shift.external_id for shift in shifts))
    for shift in shifts:
        if shift.ends_at <= shift.starts_at:
            raise InvalidSnapshot("shift must end after it starts")
        if shift.branch_external_id not in memberships.get(
            shift.employee_external_id, ()
        ):
            raise InvalidSnapshot("shift requires an employee assigned to its branch")

    return SourceSnapshot(branches, employees, services, shifts)
