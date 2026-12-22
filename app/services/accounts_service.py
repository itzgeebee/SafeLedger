"""
Accounts service - business logic for account operations.
Follows Separation of Concerns: Router → Service → Repository
"""

import logging
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.exceptions import (
    AccountAlreadyExistsError,
    AccountNotFoundError,
    InvalidAccountError,
    UnauthorizedActionError,
)
from app.infrastructure.repositories.accounts_repo import AccountsRepository
from app.middleware.auth import CurrentUser
from app.models.account import Account, AccountType
from app.models.ledger_entry import Journal, LedgerEntry
from app.schemas.account import StatementEntry, StatementPage
from app.services.balance_service import BalanceService

logger = logging.getLogger(__name__)


class AccountsService:
    """
    Service layer for account operations.

    Handles business logic and orchestrates repository calls.
    Should NOT contain HTTP-specific logic.
    """

    def __init__(self, session: AsyncSession, *, actor: CurrentUser):
        self.actor = actor
        self.session = session
        self.accounts_repo = AccountsRepository(session)
        self.balance_service = BalanceService(session)

    def _authorize(self, owner_id: str | None) -> None:
        if owner_id != self.actor.user_id and not self.actor.has_scope("admin"):
            raise UnauthorizedActionError("Owner or administrator required")

    async def get_account(self, account_id: UUID) -> Account:
        """
        Get account by ID.

        Returns the full Account model with all fields.
        Raises AccountNotFoundError if not found.
        """
        stmt = select(Account).where(Account.id == account_id)
        result = await self.session.execute(stmt)
        account = result.scalar_one_or_none()

        if not account:
            raise AccountNotFoundError(f"Account {account_id} not found")

        self._authorize(account.owner_id)
        return account

    async def get_account_balance(
        self,
        account_id: UUID,
        currency: str,
    ) -> Decimal:
        """
        Get account balance for a specific currency.

        First verifies account exists, then retrieves balance.
        """
        # Verify account exists
        account = await self.accounts_repo.get_ledger_account(account_id)
        self._authorize(account.owner_id)

        # Get balance
        balance = await self.balance_service.get_balance(account_id, currency)
        return balance

    async def create_account(
        self,
        *,
        owner_id: str | None,
        currency: str,
        account_type: str,
    ) -> Account:
        """
        Create a new account.

        Validates:
        - Account type is valid (USER, SYSTEM, SETTLEMENT)
        - USER accounts require owner_id
        - SYSTEM/SETTLEMENT accounts must not have owner_id
        """
        # Validate account type
        try:
            acc_type = AccountType(account_type)
        except ValueError:
            raise InvalidAccountError(
                f"Invalid account_type '{account_type}'. Must be one of: USER, SYSTEM, SETTLEMENT"
            )

        # Validate owner_id requirements
        if acc_type == AccountType.USER and not owner_id:
            raise InvalidAccountError("owner_id is required for USER accounts")

        if acc_type != AccountType.USER and owner_id:
            raise InvalidAccountError(
                "owner_id must be null for SYSTEM and SETTLEMENT accounts"
            )

        self._authorize(owner_id)
        # Create account
        account = Account(
            owner_id=owner_id,
            currency=currency.upper(),
            account_type=acc_type,
        )

        from sqlalchemy.exc import IntegrityError

        try:
            self.session.add(account)
            await self.session.flush()
        except IntegrityError:
            raise AccountAlreadyExistsError(
                f"Account for owner {owner_id} with currency {currency} already exists"
            )

        logger.info(
            f"Account created: {account.id} (type={account_type}, currency={currency})"
        )
        return account

    async def deactivate_account(self, account_id: UUID) -> Account:
        """
        Deactivate an account.

        Deactivated accounts cannot be used in transfers.
        """
        account = await self.get_account(account_id)

        if not account.is_active:
            raise InvalidAccountError(f"Account {account_id} is already inactive")

        account.is_active = False
        await self.session.flush()

        logger.info(f"Account deactivated: {account_id}")
        return account

    async def activate_account(self, account_id: UUID) -> Account:
        """
        Activate a deactivated account.
        """
        account = await self.get_account(account_id)

        if account.is_active:
            raise InvalidAccountError(f"Account {account_id} is already active")

        account.is_active = True
        await self.session.flush()

        logger.info(f"Account activated: {account_id}")
        return account

    async def get_accounts_by_owner(self, owner_id: str) -> list[Account]:
        """
        Get all accounts for a specific owner.
        """
        self._authorize(owner_id)
        stmt = select(Account).where(Account.owner_id == owner_id)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def statement(
        self,
        account_id: UUID,
        *,
        start: datetime | None,
        end: datetime | None,
        cursor: UUID | None,
        limit: int,
    ) -> StatementPage:
        await self.get_account(account_id)
        if start and end and start >= end:
            raise InvalidAccountError("Start must precede end")
        entry = LedgerEntry
        timestamp = func.coalesce(entry.created_at, Journal.created_at)
        query = (
            select(
                entry.id,
                entry.transaction_id,
                timestamp.label("created_at"),
                Journal.operation,
                entry.entry_type,
                entry.amount,
                entry.currency,
                Journal.reference,
                Journal.reversal_of,
            )
            .join(Journal, Journal.transaction_id == entry.transaction_id)
            .where(entry.account_id == account_id)
        )
        if start:
            query = query.where(timestamp >= start)
        if end:
            query = query.where(timestamp < end)
        if cursor:
            anchor = (
                await self.session.execute(query.where(entry.id == cursor))
            ).one_or_none()
            if not anchor:
                raise InvalidAccountError("Invalid statement cursor")
            query = query.where(
                tuple_(timestamp, entry.id) < (anchor.created_at, anchor.id)
            )
        rows = (
            (
                await self.session.execute(
                    query.order_by(timestamp.desc(), entry.id.desc()).limit(limit + 1)
                )
            )
            .mappings()
            .all()
        )
        return StatementPage(
            entries=[StatementEntry.model_validate(r) for r in rows[:limit]],
            next_cursor=rows[limit - 1]["id"] if len(rows) > limit else None,
        )
