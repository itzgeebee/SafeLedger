from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.exceptions import BalanceDriftError, InsufficientFundsError
from app.infrastructure.repositories.balance_repo import BalanceRepository
from app.models import Balance, Hold, LedgerEntry


class BalanceService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.balance_repo = BalanceRepository(session)

    async def get_balance(
        self,
        account_id: UUID,
        currency: str,
    ) -> Decimal:
        """
        Get balance for an account. Uses cached balance table for O(1) lookup.
        Falls back to ledger scan if cache miss (for pre-migration data).
        """
        # Try cache first
        cached = await self.balance_repo.get_balance(account_id, currency)
        if cached is not None:
            return cached

        # Fallback: calculate from ledger entries
        return await self._calculate_from_ledger(account_id, currency)

    async def _calculate_from_ledger(
        self,
        account_id: UUID,
        currency: str,
    ) -> Decimal:
        """
        Calculate balance by scanning ledger entries.
        Used as fallback for accounts without cached balance.
        """
        stmt = self._history(account_id, currency)
        result = await self.session.execute(stmt)
        balance: Decimal = result.scalar_one()

        return balance

    @staticmethod
    def _history(account_id: UUID, currency: str):
        return select(
            func.coalesce(
                func.sum(LedgerEntry.amount).filter(LedgerEntry.entry_type == "CREDIT"),
                0,
            )
            - func.coalesce(
                func.sum(LedgerEntry.amount).filter(LedgerEntry.entry_type == "DEBIT"),
                0,
            )
        ).where(
            LedgerEntry.account_id == account_id,
            LedgerEntry.currency == currency,
        )

    async def snapshot(
        self, account_id: UUID, currency: str, *, exclude_hold: UUID | None = None
    ) -> tuple[Decimal, Decimal]:
        """Read posted and reserved funds at one PostgreSQL snapshot."""
        cached = (
            select(Balance.balance)
            .filter_by(account_id=account_id, currency=currency)
            .scalar_subquery()
        )
        # Compare the projection and journal in a single snapshot. Debit callers
        # already hold the account lock, including during capture and reversal.
        book = self._history(account_id, currency).scalar_subquery()
        held = select(
            func.coalesce(func.sum(Hold.amount - Hold.captured_amount), 0)
        ).where(
            Hold.source_account_id == account_id,
            Hold.currency == currency,
            Hold.active(),
        )
        if exclude_hold is not None:
            held = held.where(Hold.id != exclude_hold)
        posted, projection, reserved = (
            await self.session.execute(select(book, cached, held.scalar_subquery()))
        ).one()
        if projection is not None and projection != posted:
            raise BalanceDriftError()
        return posted, reserved

    async def ensure_sufficient_funds(
        self,
        account_id: UUID,
        currency: str,
        required_amount: Decimal,
        account_type: str = "USER",
        *,
        exclude_hold: UUID | None = None,
    ) -> None:
        """
        Verify that an account has enough funds for a debit.
        Infrastructure accounts (SYSTEM/SETTLEMENT) are allowed to go negative.
        """
        if account_type != "USER":
            return

        book, held = await self.snapshot(
            account_id, currency, exclude_hold=exclude_hold
        )
        balance = book - held

        if balance < required_amount:
            raise InsufficientFundsError(
                f"Insufficient funds: balance={balance}, required={required_amount}"
            )
