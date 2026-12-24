"""Peer transfers with two fractional digits. No service configuration or I/O on import."""

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from threading import Lock
from typing import Protocol, runtime_checkable
from uuid import UUID, uuid4


class Conflict(Exception):
    """This scoped key already identifies different terms."""


class InvalidConfirmation(Exception):
    """Reconcile the original key before attempting another posting."""


def _minor(value: Decimal) -> int:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("Expected a finite Decimal")
    if value.is_signed() or value >= 10**16 or value.as_tuple().exponent < -2:
        raise ValueError("Expected nonnegative NUMERIC(18,2) money")
    # Avoid rounding under the caller's decimal context.
    if not value:
        return 0
    numerator, denominator = value.as_integer_ratio()
    return numerator * 100 // denominator


@dataclass(frozen=True, slots=True)
class Line:
    """Signed minor units. None denotes the configured fee account."""

    account: UUID | None
    minor: int


@dataclass(frozen=True, slots=True, kw_only=True)
class Transfer:
    tenant: str
    actor: UUID
    key: str
    source: UUID
    destination: UUID
    currency: str
    amount: Decimal
    fee: Decimal = Decimal(0)
    reference: str | None = None

    def __post_init__(self) -> None:
        for value, pattern in (
            (self.tenant, r"[a-z][a-z0-9_-]{0,47}"),
            (self.key, r"[ -~]{1,128}"),
            (self.currency, r"[A-Z]{3}"),
        ):
            if (
                not isinstance(value, str)
                or not re.fullmatch(pattern, value)
                or value != value.strip()
            ):
                raise ValueError("Invalid tenant, key or currency")
        if (
            not all(
                isinstance(uid, UUID)
                for uid in (self.actor, self.source, self.destination)
            )
            or self.source == self.destination
        ):
            raise ValueError("Expected UUIDs and distinct accounts")
        if self.reference is not None and (
            not isinstance(self.reference, str) or len(self.reference) > 128
        ):
            raise ValueError("Invalid reference")
        amount, fee = _minor(self.amount), _minor(self.fee)
        if not amount or amount + fee >= 10**18:
            raise ValueError("Invalid principal or total debit")

    @property
    def lines(self) -> tuple[Line, ...]:
        amount, fee = _minor(self.amount), _minor(self.fee)
        lines = (Line(self.source, -amount - fee), Line(self.destination, amount))
        return lines + (Line(None, fee),) if fee else lines


@dataclass(frozen=True, slots=True)
class Receipt:
    transaction_id: UUID
    transfer: Transfer


class Store(Protocol):
    async def post(self, transfer: Transfer) -> Receipt:
        """Atomically post or return the existing receipt. Raise Conflict on changed terms."""
        ...


class UnsupportedCapability(Exception):
    """The selected adapter does not implement this optional operation."""


@runtime_checkable
class RecoveryStore(Store, Protocol):
    async def lookup(self, transfer: Transfer) -> Receipt | None: ...


class HoldView(Protocol):
    @property
    def id(self) -> UUID: ...
    @property
    def status(self) -> str: ...
    @property
    def remaining_amount(self) -> Decimal: ...


@runtime_checkable
class HoldStore(Store, Protocol):
    async def reserve(
        self,
        source: UUID,
        destination: UUID,
        amount: Decimal,
        currency: str,
        *,
        key: str,
        expires_at: datetime | None = None,
        reference: str | None = None,
    ) -> HoldView: ...
    async def capture(
        self, hold_id: UUID, amount: Decimal, *, key: str
    ) -> HoldView: ...
    async def release(self, hold_id: UUID) -> HoldView: ...
    async def hold(self, hold_id: UUID) -> HoldView: ...
    async def receipt(self, key: str, *, hold_id: UUID | None = None) -> HoldView: ...


@dataclass(frozen=True, slots=True)
class Engine:
    store: Store

    async def post(self, transfer: Transfer) -> Receipt:
        if not isinstance(transfer, Transfer):
            raise TypeError("Expected a Transfer")
        return self._confirm(transfer, await self.store.post(transfer))

    def holds(self) -> HoldStore:
        if not isinstance(self.store, HoldStore):
            raise UnsupportedCapability("Holds unavailable")
        return self.store

    async def lookup(self, transfer: Transfer) -> Receipt | None:
        if not isinstance(transfer, Transfer):
            raise TypeError("Expected a Transfer")
        if not isinstance(self.store, RecoveryStore):
            raise UnsupportedCapability("Transfer recovery unavailable")
        result = await self.store.lookup(transfer)
        return None if result is None else self._confirm(transfer, result)

    @staticmethod
    def _confirm(transfer: Transfer, result: Receipt) -> Receipt:
        if (
            not isinstance(result, Receipt)
            or not isinstance(result.transaction_id, UUID)
            or result.transfer != transfer
        ):
            raise InvalidConfirmation("Invalid or mismatched posting")
        return result


class MemoryStore:
    """Process-local replay simulator. No balance checks or durability."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._receipts: dict[tuple[str, UUID, str], Receipt] = {}

    async def post(self, transfer: Transfer) -> Receipt:
        scope = transfer.tenant, transfer.actor, transfer.key
        with self._lock:
            prior = self._receipts.get(scope)
            if prior is not None:
                if prior.transfer != transfer:
                    raise Conflict("Key reused with different terms")
                return prior
            receipt = Receipt(uuid4(), transfer)
            self._receipts[scope] = receipt
            return receipt
