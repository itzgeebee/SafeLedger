"""Internal PostgreSQL integration. A receipt is provisional until host commit."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenants import check_binding
from app.middleware.auth import CurrentUser
from app.schemas.transfer import TransferRequest, TransferResponse
from app.services.audit_service import AuditService
from app.services.transfer_service import TransferService


async def post(
    db: AsyncSession,
    actor: CurrentUser,
    payload: TransferRequest,
    key: str,
    *,
    tenant: str = "default",
    ip_address: str | None = None,
    request_id: str | None = None,
) -> TransferResponse:
    """Host supplies the authenticated actor, tenant and active transaction."""
    if not db.in_transaction() or db.get_bind().dialect.name != "postgresql":
        raise RuntimeError("An active PostgreSQL transaction is required")
    if not key.strip():
        raise ValueError("An idempotency key is required")
    async with db.begin_nested():
        await check_binding(db, tenant)
        receipt, replayed = await TransferService(db, actor=actor).execute_with_outcome(
            payload=payload, idempotency_key=key
        )
        await AuditService(db).log_transfer(
            transaction_id=str(receipt.transaction_id),
            source_account_id=str(receipt.source_account_id),
            destination_account_id=str(receipt.destination_account_id),
            amount=str(receipt.amount),
            currency=receipt.currency,
            replayed=replayed,
            actor_id=actor.user_id,
            ip_address=ip_address,
            request_id=request_id,
        )
    return receipt
