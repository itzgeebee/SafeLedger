"""Optional bridge for hosts with the server and safeledger-engine installed."""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Context, Decimal, localcontext
from uuid import UUID

from safeledger_engine import Conflict, InvalidConfirmation, Receipt, Transfer
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenants import check_binding
from app.domain.exceptions import IdempotencyKeyConflictError
from app.engine import post
from app.infrastructure.repositories.idempotency_repo import IdempotencyRepository
from app.middleware.auth import CurrentUser
from app.schemas.hold import CaptureRequest, HoldRequest, HoldResponse
from app.schemas.transfer import TransferRequest, TransferResponse
from app.services.holds import HoldService
from app.services.transfer_service import request_terms


@dataclass(frozen=True)
class PostgresStore:
    db: AsyncSession
    actor: CurrentUser
    tenant: str
    max_amount: Decimal | None = None

    def _payload(self, transfer: Transfer) -> TransferRequest:
        if transfer.tenant != self.tenant or str(transfer.actor) != self.actor.user_id:
            raise PermissionError("Command outside host scope")
        return TransferRequest(
            source_account_id=transfer.source,
            destination_account_id=transfer.destination,
            amount=transfer.amount,
            fee_amount=transfer.fee,
            currency=transfer.currency,
            reference=transfer.reference,
        )

    @staticmethod
    def _receipt(
        transfer: Transfer, payload: TransferRequest, result: TransferResponse
    ) -> Receipt:
        if result.status != "SUCCESS" or any(
            getattr(result, field) != getattr(payload, field)
            for field in (
                "source_account_id",
                "destination_account_id",
                "amount",
                "fee_amount",
                "currency",
            )
        ):
            raise InvalidConfirmation("Unexpected PostgreSQL receipt")
        return Receipt(result.transaction_id, transfer)

    async def post(self, transfer: Transfer) -> Receipt:
        with localcontext(Context(prec=38)):
            payload = self._payload(transfer)
            try:
                result = await post(
                    self.db,
                    self.actor,
                    payload,
                    transfer.key,
                    tenant=self.tenant,
                    max_amount=self.max_amount,
                )
            except IdempotencyKeyConflictError as exc:
                raise Conflict("Key reused with different terms") from exc
            return self._receipt(transfer, payload, result)

    async def lookup(self, transfer: Transfer) -> Receipt | None:
        """Read the original result. Absence does not rule out an in-flight write."""
        if not self.actor.has_scope("transfers:read"):
            raise PermissionError("Read scope required")
        _require_transaction(self.db)
        with localcontext(Context(prec=38)), self.db.no_autoflush:
            payload = self._payload(transfer)
            await check_binding(self.db, self.tenant)
            try:
                record = await IdempotencyRepository(self.db).validate_or_reuse(
                    key=transfer.key,
                    scope=f"transfer:{self.actor.user_id}",
                    payload=request_terms(payload),
                )
            except IdempotencyKeyConflictError as exc:
                raise Conflict("Key requires reconciliation") from exc
            if record is None:
                return None
            if not record.response_body:
                raise InvalidConfirmation("Incomplete transfer receipt")
            try:
                result = TransferResponse.model_validate_json(record.response_body)
            except ValueError as exc:
                raise InvalidConfirmation("Malformed transfer receipt") from exc
            return self._receipt(transfer, payload, result)

    @asynccontextmanager
    async def _holds(self, *, read=False):
        _require_transaction(self.db)
        if read and not self.actor.has_scope("transfers:read"):
            raise PermissionError("Read scope required")
        with localcontext(Context(prec=38)):
            async with self.db.begin_nested():
                await check_binding(self.db, self.tenant)
                yield HoldService(self.db, self.actor, max_amount=self.max_amount)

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
    ) -> HoldResponse:
        async with self._holds() as service:
            terms = HoldRequest(
                source_account_id=source,
                destination_account_id=destination,
                amount=amount,
                currency=currency,
                expires_at=expires_at,
                reference=reference,
            )
            return await service.reserve(terms, key)

    async def capture(
        self, hold_id: UUID, amount: Decimal, *, key: str
    ) -> HoldResponse:
        async with self._holds() as service:
            return await service.finish(
                hold_id, capture=True, request=CaptureRequest(amount=amount), key=key
            )

    async def release(self, hold_id: UUID) -> HoldResponse:
        async with self._holds() as service:
            return await service.finish(hold_id, capture=False)

    async def hold(self, hold_id: UUID) -> HoldResponse:
        async with self._holds(read=True) as service:
            return await service.describe(await service.get(hold_id))

    async def receipt(self, key: str, *, hold_id: UUID | None = None) -> HoldResponse:
        async with self._holds(read=True) as service:
            return await service.receipt(key, hold_id)


def _require_transaction(db: AsyncSession) -> None:
    if not db.in_transaction() or db.get_bind().dialect.name != "postgresql":
        raise RuntimeError("An active PostgreSQL transaction is required")


@asynccontextmanager
async def transaction(
    sessions, actor: CurrentUser, tenant: str, *, max_amount: Decimal | None = None
):
    """Open one host session. Return results only after leaving this context."""
    async with sessions.begin() as db:
        _require_transaction(db)
        await check_binding(db, tenant)
        yield PostgresStore(db, actor, tenant, max_amount)
