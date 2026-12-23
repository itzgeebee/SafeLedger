"""Optional bridge for hosts with the server and safeledger-engine installed."""

from dataclasses import dataclass
from decimal import Decimal, localcontext, Context

from safeledger_engine import Conflict, InvalidConfirmation, Receipt, Transfer
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.exceptions import IdempotencyKeyConflictError
from app.engine import post
from app.middleware.auth import CurrentUser
from app.schemas.transfer import TransferRequest


@dataclass(frozen=True)
class PostgresStore:
    db: AsyncSession
    actor: CurrentUser
    tenant: str
    max_amount: Decimal | None = None

    async def post(self, transfer: Transfer) -> Receipt:
        if transfer.tenant != self.tenant or str(transfer.actor) != self.actor.user_id:
            raise PermissionError("Command outside host scope")
        with localcontext(Context(prec=38)):
            payload = TransferRequest(
                source_account_id=transfer.source,
                destination_account_id=transfer.destination,
                amount=transfer.amount,
                fee_amount=transfer.fee,
                currency=transfer.currency,
                reference=transfer.reference,
            )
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
