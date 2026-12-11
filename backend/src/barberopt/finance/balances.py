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
        remaining, allocations = self.cover_advances(amount)
        self.due += remaining
        if operation.kind in {"opening", "adjustment"} and allocations:
            self.credit_allocations[operation.id] = allocations

    def debit(self, operation: FinanceOperation, amount: int) -> None:
        reduction = min(self.due, amount)
        self.due -= reduction
        outstanding = amount - reduction
        if not outstanding:
            return
        deficit = _Deficit(operation, uncovered=outstanding)
        for identifier, cash in self.cash.items():
            allocation = min(deficit.uncovered, cash.unallocated)
            if allocation:
                deficit.cash[identifier] = allocation
                cash.allocated_overpayment += allocation
                deficit.uncovered -= allocation
            if not deficit.uncovered:
                break
        self.deficits[operation.id] = deficit

    def retire_deficit(self, operation_id: UUID) -> int:
        deficit = self.deficits.pop(operation_id, None)
        if deficit is None:
            return 0
        for identifier, amount in deficit.cash.items():
            self.cash[identifier].allocated_overpayment -= amount
        return deficit.uncovered + sum(deficit.cash.values())

    def reverse(self, operation: FinanceOperation) -> None:
        source = self.operations[operation.related_operation_id]
        amount = operation.amount_kopecks
        if amount > 0:
            amount -= self.retire_deficit(source.id)
            # Remove only the still-open advance and excess supported by this cash document.
            if cash := self.cash.pop(source.id, None):
                amount -= cash.advance
                for deficit in self.deficits.values():
                    amount -= deficit.cash.pop(source.id, 0)
            self.credit(operation, amount)
        elif amount < 0:
            remaining = -amount
            # A voided credit no longer settles the still-valid advances it paid down.
            for identifier, previous in self.credit_allocations.get(
                source.id, {}
            ).items():
                if cash := self.cash.get(identifier):
                    restored = min(previous, cash.unallocated)
                    cash.advance += restored
                    remaining -= restored
            self.debit(operation, remaining)
            self.due, _ = self.cover_advances(self.due)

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
