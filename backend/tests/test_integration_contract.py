from dataclasses import replace
from datetime import UTC, datetime
from unittest import TestCase

from barberopt.integrations.contracts import (
    InvalidSnapshot,
    SourceSnapshot,
    normalize_snapshot,
)
from barberopt.integrations.synthetic import SyntheticSource


class SourceContractTest(TestCase):
    def setUp(self) -> None:
        self.snapshot = SyntheticSource("Europe/Moscow").fetch_snapshot()

    def test_synthetic_source_is_stable(self) -> None:
        snapshot = normalize_snapshot(self.snapshot)
        self.assertEqual(
            self.snapshot, SyntheticSource("Europe/Moscow").fetch_snapshot()
        )
        self.assertEqual(
            {shift.branch_external_id for shift in snapshot.shifts},
            {"branch-1", "branch-2"},
        )
        self.assertEqual(
            {shift.employee_external_id for shift in snapshot.shifts}, {"employee-1"}
        )
        self.assertEqual(
            {service.category for service in snapshot.services},
            {"haircut", "head_camouflage", "beard_camouflage"},
        )
        self.assertEqual(
            snapshot.shifts[0].starts_at, datetime(2030, 1, 7, 6, tzinfo=UTC)
        )
        self.assertIs(snapshot.shifts[0].starts_at.tzinfo, UTC)

    def test_normalizes_text_and_membership_order(self) -> None:
        first_branch = replace(
            self.snapshot.branches[0], code=" DEMO-1 ", name=" Демо филиал 1 "
        )
        employee = replace(
            self.snapshot.employees[0], branch_external_ids=(" branch-2 ", "branch-1")
        )
        snapshot = replace(
            self.snapshot,
            branches=(first_branch, self.snapshot.branches[1]),
            employees=(employee,),
        )
        normalized = normalize_snapshot(snapshot)
        self.assertEqual(normalized.branches, self.snapshot.branches)
        self.assertEqual(normalized.employees, self.snapshot.employees)

    def test_empty_snapshot_is_a_valid_result(self) -> None:
        self.assertTrue(normalize_snapshot(SourceSnapshot((), (), (), ())).is_empty)

    def test_rejects_incomplete_or_duplicate_records(self) -> None:
        employee = self.snapshot.employees[0]
        shift = self.snapshot.shifts[0]
        invalid_snapshots = (
            replace(self.snapshot, branches=(self.snapshot.branches[0],) * 2),
            replace(
                self.snapshot,
                employees=(replace(employee, branch_external_ids=("missing",)),),
            ),
            replace(
                self.snapshot,
                employees=(replace(employee, branch_external_ids=("branch-2",)),),
            ),
            replace(
                self.snapshot, shifts=(replace(shift, employee_external_id="missing"),)
            ),
            replace(
                self.snapshot,
                shifts=(
                    replace(shift, starts_at=shift.starts_at.replace(tzinfo=None)),
                ),
            ),
            replace(self.snapshot, shifts=(replace(shift, ends_at=shift.starts_at),)),
        )
        for snapshot in invalid_snapshots:
            with self.subTest(snapshot=snapshot), self.assertRaises(InvalidSnapshot):
                normalize_snapshot(snapshot)
