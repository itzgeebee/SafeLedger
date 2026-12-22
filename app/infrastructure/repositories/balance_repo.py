from decimal import Decimal
from uuid import UUID

from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.balance import Balance
from app.models.ledger_entry import LedgerEntry


class BalanceRepository:
    """
    Repository for managing cached balance records.
    All operations are designed to be called within an existing transaction.
    """

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_balance(
        self,
        account_id: UUID,
        currency: str,
    ) -> Decimal | None:
        """
        Get cached balance for an account. Returns None if no cache exists.
        """
        stmt = select(Balance.balance).where(
            Balance.account_id == account_id,
            Balance.currency == currency,
        )
        result = await self.session.execute(stmt)
        row = result.scalar_one_or_none()
        return row

    async def initialize(self, account_id: UUID, currency: str) -> None:
        """Caller holds the account lock. Scan history only on a cache miss."""
        if await self.get_balance(account_id, currency) is not None:
            return
        signed = case(
            (LedgerEntry.entry_type == "CREDIT", LedgerEntry.amount),
            else_=-LedgerEntry.amount,
        )
        opening = (
            select(func.coalesce(func.sum(signed), 0))
            .where(
                LedgerEntry.account_id == account_id, LedgerEntry.currency == currency
            )
            .scalar_subquery()
        )
        await self.session.execute(
            pg_insert(Balance)
            .values(account_id=account_id, currency=currency, balance=opening)
            .on_conflict_do_nothing(constraint="uq_balance_account_currency")
        )

    async def adjust(self, account_id: UUID, currency: str, delta: Decimal) -> None:
        result = await self.session.execute(
            update(Balance)
            .where(Balance.account_id == account_id, Balance.currency == currency)
            .values(balance=Balance.balance + delta, updated_at=func.now())
        )
        if result.rowcount != 1:
            raise RuntimeError("Missing balance projection during posting")
