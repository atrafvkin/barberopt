"""Reproduce the payable, deliberate advances and disputed balances from the journal."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from uuid import UUID

from barberopt.finance.models import FinanceOperation


@dataclass(frozen=True, slots=True)
class Overpayment:
    operation_id: UUID
    amount_kopecks: int
    kind: str
    reason: str | None


@dataclass(frozen=True, slots=True)
class FinanceBalance:
    revision: int
    balance_kopecks: int
    due_kopecks: int
    advance_kopecks: int
    overpayment_kopecks: int
    unreconciled_debit_kopecks: int
    overpayments: tuple[Overpayment, ...]
    unreconciled_debits: tuple[Overpayment, ...]


@dataclass(slots=True)
class _Cash:
    total: int
    advance: int
    allocated_overpayment: int = 0

    @property
    def unallocated(self) -> int:
        return self.total - self.advance - self.allocated_overpayment


@dataclass(slots=True)
class _Deficit:
    operation: FinanceOperation
    uncovered: int
    cash: dict[UUID, int] = field(default_factory=dict)


class _Projection:
    def __init__(self) -> None:
        self.due = 0
        self.cash: dict[UUID, _Cash] = {}
        self.deficits: dict[UUID, _Deficit] = {}
        self.operations: dict[UUID, FinanceOperation] = {}
        self.credit_allocations: dict[UUID, dict[UUID, int]] = {}
        self.payable_credits: dict[UUID, int] = {}
        self.spent_credits: dict[UUID, dict[UUID, int]] = {}

    def cover_advances(self, credit: int) -> tuple[int, dict[UUID, int]]:
        allocations = {}
        for operation_id, cash in self.cash.items():
            if credit <= 0:
                break
            covered = min(credit, cash.advance)
            if covered:
                cash.advance -= covered
                credit -= covered
                allocations[operation_id] = covered
        return credit, allocations

    def credit(self, operation: FinanceOperation, amount: int) -> None:
        if operation.kind == "accrual_delta":
            amount = self.restore_report_deficits(operation.workday_id, amount)
        remaining, allocations = self.cover_advances(amount)
        self.due += remaining
        if operation.kind in {"opening", "adjustment"}:
            if remaining:
                self.payable_credits[operation.id] = (
                    self.payable_credits.get(operation.id, 0) + remaining
                )
            self.remember_advance_allocations(operation.id, allocations)

    def remember_advance_allocations(
        self, credit_id: UUID, allocations: dict[UUID, int]
    ) -> None:
        if allocations:
            prior = self.credit_allocations.setdefault(credit_id, {})
            for cash_id, amount in allocations.items():
                prior[cash_id] = prior.get(cash_id, 0) + amount

    def remember_spent_credits(self, operation: FinanceOperation, amount: int) -> None:
        for credit_id, available in self.payable_credits.items():
            if not amount:
                break
            spent = min(amount, available)
            if spent:
                self.payable_credits[credit_id] -= spent
                amount -= spent
                if operation.kind in {"payout", "adjustment", "accrual_delta"}:
                    prior = self.spent_credits.setdefault(operation.id, {})
                    prior[credit_id] = prior.get(credit_id, 0) + spent

    def settle_restored_advances(self) -> None:
        # If payable earnings clear a restored advance, preserve their source for its reversal.
        for identifier, outstanding in self.payable_credits.items():
            if outstanding:
                remaining, allocations = self.cover_advances(outstanding)
                self.payable_credits[identifier] = remaining
                self.due -= outstanding - remaining
                self.remember_advance_allocations(identifier, allocations)
        tracked = sum(self.payable_credits.values())
        untracked, _ = self.cover_advances(self.due - tracked)
        self.due = tracked + untracked

    def restore_report_deficits(self, workday_id: UUID, amount: int) -> int:
        # A newer version corrects recent reductions of this same report first.
        for deficit in reversed(self.deficits.values()):
            if not amount:
                break
            if (
                deficit.operation.kind != "accrual_delta"
                or deficit.operation.workday_id != workday_id
            ):
                continue
            # Keep evidenced excess visible while an unsupported part remains to be restored.
            uncovered = min(amount, deficit.uncovered)
            deficit.uncovered -= uncovered
            amount -= uncovered
            for identifier in reversed(deficit.cash):
                if not amount:
                    break
                released = min(amount, deficit.cash[identifier])
                deficit.cash[identifier] -= released
                self.cash[identifier].allocated_overpayment -= released
                amount -= released
        return amount

    def debit(self, operation: FinanceOperation, amount: int) -> None:
        reduction = min(self.due, amount)
        self.due -= reduction
        self.remember_spent_credits(operation, reduction)
        outstanding = amount - reduction
        if not outstanding:
            return
        deficit = self.deficits.setdefault(
            operation.id, _Deficit(operation, uncovered=0)
        )
        for identifier, cash in self.cash.items():
            allocation = min(outstanding, cash.unallocated)
            if allocation:
                deficit.cash[identifier] = deficit.cash.get(identifier, 0) + allocation
                cash.allocated_overpayment += allocation
                outstanding -= allocation
            if not outstanding:
                break
        deficit.uncovered += outstanding

    def retire_deficit(self, operation_id: UUID) -> int:
        deficit = self.deficits.pop(operation_id, None)
        if deficit is None:
            return 0
        for identifier, amount in deficit.cash.items():
            self.cash[identifier].allocated_overpayment -= amount
        return deficit.uncovered + sum(deficit.cash.values())

    def reverse_debit(
        self, operation: FinanceOperation, source: FinanceOperation
    ) -> None:
        amount = operation.amount_kopecks - self.retire_deficit(source.id)
        released_credits = self.spent_credits.pop(source.id, {})
        # Remove only the still-open advance and excess supported by this cash document.
        if cash := self.cash.pop(source.id, None):
            amount -= cash.advance
            for deficit in self.deficits.values():
                amount -= deficit.cash.pop(source.id, 0)
            for credit_id, allocations in self.credit_allocations.items():
                if previously_covered := allocations.pop(source.id, 0):
                    released_credits[credit_id] = (
                        released_credits.get(credit_id, 0) + previously_covered
                    )
        for identifier, previous in released_credits.items():
            restored = min(amount, previous)
            self.credit(self.operations[identifier], restored)
            amount -= restored
        self.credit(operation, amount)

    def reverse_credit(
        self, operation: FinanceOperation, source: FinanceOperation
    ) -> None:
        available = self.payable_credits.pop(source.id, 0)
        self.due -= available
        remaining = -operation.amount_kopecks - available
        # A voided credit no longer settles the still-valid advances it paid down.
        for identifier, previous in self.credit_allocations.pop(source.id, {}).items():
            if cash := self.cash.get(identifier):
                restored = min(previous, cash.unallocated)
                cash.advance += restored
                remaining -= restored
        for identifier, allocations in tuple(self.spent_credits.items()):
            previous = allocations.pop(source.id, 0)
            debit = self.operations[identifier]
            if previous and debit.kind in {"adjustment", "accrual_delta"}:
                reapplied = min(remaining, previous)
                self.debit(debit, reapplied)
                remaining -= reapplied
        self.debit(operation, remaining)
        self.settle_restored_advances()

    def reverse(self, operation: FinanceOperation) -> None:
        source = self.operations[operation.related_operation_id]
        if operation.amount_kopecks > 0:
            self.reverse_debit(operation, source)
        elif operation.amount_kopecks < 0:
            self.reverse_credit(operation, source)

    def apply(self, operation: FinanceOperation) -> None:
        self.operations[operation.id] = operation
        amount = operation.amount_kopecks
        if operation.kind == "payout":
            self.cash[operation.id] = _Cash(
                operation.payout_total_kopecks, operation.payout_advance_kopecks
            )
            self.debit(operation, operation.payout_settlement_kopecks)
        elif operation.kind == "reversal":
            self.reverse(operation)
        elif operation.kind == "opening" and amount < 0:
            self.cash[operation.id] = _Cash(-amount, -amount)
        elif amount > 0:
            self.credit(operation, amount)
        elif amount < 0:
            self.debit(operation, -amount)

    def issues(self, *, evidenced_cash: bool) -> tuple[Overpayment, ...]:
        result = []
        for deficit in self.deficits.values():
            operation = deficit.operation
            amount = sum(deficit.cash.values()) if evidenced_cash else deficit.uncovered
            if amount:
                result.append(
                    Overpayment(operation.id, amount, operation.kind, operation.reason)
                )
        return tuple(result)


def fold_balance(operations: Iterable[FinanceOperation]) -> FinanceBalance:
    """Apply one employee's operations in posting order, regardless of report dates."""
    projection = _Projection()
    balance = revision = 0
    account = None
    for operation in sorted(operations, key=lambda row: row.sequence):
        target = (operation.organization_id, operation.employee_id)
        if (
            account is not None and account != target
        ) or operation.sequence != revision + 1:
            raise ValueError("invalid financial operation order or account")
        account = target
        revision = operation.sequence
        balance += operation.amount_kopecks
        projection.apply(operation)
    overpayments = projection.issues(evidenced_cash=True)
    unreconciled = projection.issues(evidenced_cash=False)
    return FinanceBalance(
        revision=revision,
        balance_kopecks=balance,
        due_kopecks=projection.due,
        advance_kopecks=sum(cash.advance for cash in projection.cash.values()),
        overpayment_kopecks=sum(item.amount_kopecks for item in overpayments),
        unreconciled_debit_kopecks=sum(item.amount_kopecks for item in unreconciled),
        overpayments=overpayments,
        unreconciled_debits=unreconciled,
    )
