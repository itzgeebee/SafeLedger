from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.domain.exceptions import (
    IdempotencyKeyConflictError,
    InvalidTransferError,
    TransactionNotFoundError,
    UnauthorizedActionError,
)
from app.domain.ledger import Ledger
from app.infrastructure.advisory_lock import pg_advisory_lock
from app.infrastructure.repositories.accounts_repo import AccountsRepository
from app.infrastructure.repositories.ledger_repo import LedgerRepository
from app.middleware.auth import CurrentUser
from app.models import Hold
from app.models.payments import HoldCapture
from app.schemas.hold import CaptureRequest, HoldRequest, HoldResponse
from app.services.balance_service import BalanceService


class HoldService:
    """Mutations use the caller's transaction, including the journal and outbox."""

    def __init__(self, session: AsyncSession, actor: CurrentUser):
        self.session = session
        self.actor = actor
        self.accounts = AccountsRepository(session)
        self.balances = BalanceService(session)

    def require_write(self):
        if not self.actor.has_scope("transfers:write"):
            raise UnauthorizedActionError()

    async def _accounts(self, terms: HoldRequest | Hold):
        ids = sorted([terms.source_account_id, terms.destination_account_id], key=str)
        locked = await self.accounts.get_accounts_for_update(ids)
        source = locked[terms.source_account_id]
        destination = locked[terms.destination_account_id]
        if (
            source.owner_id != self.actor.user_id
            or source.account_type != "USER"
            or destination.account_type != "USER"
        ):
            raise UnauthorizedActionError()
        for account in (source, destination):
            account.ensure_active()
            account.ensure_currency(terms.currency)
        return source, destination

    async def reserve(self, terms: HoldRequest, key: str) -> HoldResponse:
        self.require_write()
        owner = self.actor.user_id
        await pg_advisory_lock(self.session, [f"hold:{owner}:{key}"])
        existing = await self.session.scalar(
            select(Hold).filter_by(owner_id=owner, request_key=key)
        )
        if existing:
            if any(getattr(existing, k) != v for k, v in terms.model_dump().items()):
                raise IdempotencyKeyConflictError()
            return await self.describe(existing)
        if (
            terms.source_account_id == terms.destination_account_id
            or terms.amount > get_settings().MAX_TRANSACTION_AMOUNT
        ):
            raise InvalidTransferError("Invalid hold destination or amount")
        source, _ = await self._accounts(terms)
        await self.balances.ensure_sufficient_funds(
            source.id, terms.currency, terms.amount
        )
        if await self._expired(terms):
            raise InvalidTransferError("Expiry must be in the future")
        hold = Hold(owner_id=owner, request_key=key, **terms.model_dump())
        self.session.add(hold)
        await self.session.flush()
        return HoldResponse.model_validate(hold)

    async def get(self, hold_id: UUID, *, lock: bool = False) -> Hold:
        query = select(Hold).filter_by(id=hold_id, owner_id=self.actor.user_id)
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        hold = await self.session.scalar(query)
        if hold is None:
            raise TransactionNotFoundError("Hold not found")
        return hold

    async def _expired(self, hold):
        return (
            hold.expires_at is not None
            and hold.expires_at
            <= await self.session.scalar(select(func.clock_timestamp()))
        )

    async def describe(self, hold):
        result = HoldResponse.model_validate(hold)
        if result.status == "reserved" and await self._expired(hold):
            result.status = "expired"
        return result

    async def finish(
        self,
        hold_id: UUID,
        *,
        capture: bool,
        request: CaptureRequest | None = None,
        key: str | None = None,
    ) -> HoldResponse:
        self.require_write()
        hold = await self.get(hold_id, lock=True)
        requested = request.amount if request else None
        if request and (not capture or not key or not key.strip()):
            raise InvalidTransferError(
                "Amount-based capture requires an idempotency key"
            )
        # Serialize both replay lookup and posting on the hold, even on terminal retries.
        if capture and key:
            saved = await self.session.get(HoldCapture, (hold.id, key))
            if saved:
                if saved.requested != requested:
                    raise IdempotencyKeyConflictError()
                return HoldResponse.model_validate(saved.response)
        target = "captured" if capture else "released"
        if hold.status == target and not request:
            return HoldResponse.model_validate(hold)
        if hold.status != "reserved":
            raise IdempotencyKeyConflictError("Hold has already been finalized")
        if capture:
            source, destination = await self._accounts(hold)
            remaining = hold.amount - hold.captured_amount
            amount = requested if request else remaining
            if amount > remaining:
                raise InvalidTransferError("Capture exceeds remaining reservation")
            await self.balances.ensure_sufficient_funds(
                source.id, hold.currency, remaining, exclude_hold=hold.id
            )
            if await self._expired(hold):
                raise IdempotencyKeyConflictError("Hold expired")
            posting = Ledger.transfer(
                source=source,
                destination=destination,
                fee_account=None,
                amount=amount,
                fee_amount=Decimal(0),
                currency=hold.currency,
            )
            await LedgerRepository(self.session).persist_transaction(
                posting,
                actor_id=self.actor.user_id,
                operation="capture",
                reference=hold.reference,
            )
            hold.transaction_id = posting.transaction_id
            hold.captured_amount += amount
            if amount == remaining:
                hold.status = "captured"
        else:
            await self.accounts.get_accounts_for_update([hold.source_account_id])
            if await self._expired(hold):
                raise IdempotencyKeyConflictError("Hold expired")
            hold.status = "released"
        await self.session.flush()
        result = HoldResponse.model_validate(hold)
        if capture and key:
            self.session.add(
                HoldCapture(
                    hold_id=hold.id,
                    request_key=key,
                    requested=requested,
                    transaction_id=hold.transaction_id,
                    response=result.model_dump(
                        mode="json", exclude={"remaining_amount"}
                    ),
                )
            )
            await self.session.flush()
        return result
