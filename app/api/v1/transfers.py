import logging
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app import engine
from app.api.v1.errors import map_transfer_exception
from app.api.v1.money import PaymentRoute
from app.api.v1.utils import get_client_ip, get_request_id
from app.config import get_settings
from app.db.db import get_db
from app.infrastructure.repositories.idempotency_repo import IdempotencyRepository
from app.middleware.auth import CurrentUser, verify_jwt
from app.middleware.integrations import read_transfers, write_transfers
from app.middleware.rate_limit import rate_limit
from app.schemas.transfer import Transfer, TransferRequest, TransferResponse
from app.services.audit_service import AuditService
from app.services.reversal_services import ReversalService
from app.services.transfer_service import TransferService

logger = logging.getLogger(__name__)

router = APIRouter(route_class=PaymentRoute, tags=["Transfers"])


# Endpoints


@router.post(
    "/transfers",
    response_model=TransferResponse,
    dependencies=[Depends(rate_limit)],
)
async def create_p2p_transfer(
    payload: TransferRequest,
    request: Request,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    current_user: CurrentUser = Depends(write_transfers),
    db: AsyncSession = Depends(get_db),
):
    try:
        if not db.in_transaction():
            await db.begin()
        response = await engine.post(
            db,
            current_user,
            payload,
            idempotency_key,
            tenant=db.info.get("tenant", "default"),
            max_amount=Decimal(get_settings().MAX_TRANSACTION_AMOUNT),
            ip_address=get_client_ip(request),
            request_id=get_request_id(request),
        )
        await db.commit()
        return response
    except Exception as e:
        await db.rollback()
        raise map_transfer_exception(e)


@router.post(
    "/transfers/external",
    response_model=TransferResponse,
    dependencies=[Depends(rate_limit)],
)
async def create_external_transfer(
    payload: Transfer,
    request: Request,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    current_user: CurrentUser = Depends(write_transfers),
    db: AsyncSession = Depends(get_db),
):
    service = TransferService(db, actor=current_user)
    audit = AuditService(db)

    try:
        response, replayed = await service.execute_with_outcome(
            payload=payload,
            idempotency_key=idempotency_key,
            is_external=True,
        )

        # Audit log the successful transfer
        await audit.log_transfer(
            transaction_id=str(response.transaction_id),
            source_account_id=str(response.source_account_id),
            destination_account_id=str(response.destination_account_id),
            amount=str(response.amount),
            currency=response.currency,
            replayed=replayed,
            actor_id=current_user.user_id,
            ip_address=get_client_ip(request),
            request_id=get_request_id(request),
        )

        await db.commit()
        return response
    except Exception as e:
        await db.rollback()
        raise map_transfer_exception(e)


@router.post(
    "/transfers/{transaction_id}/reversal",
    response_model=TransferResponse,
    dependencies=[Depends(verify_jwt), Depends(rate_limit)],
)
async def reverse_transfer(
    transaction_id: UUID,
    request: Request,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    current_user: CurrentUser = Depends(verify_jwt),
    db: AsyncSession = Depends(get_db),
):
    service = ReversalService(db, actor=current_user)
    audit = AuditService(db)

    try:
        response, replayed = await service.execute_with_outcome(
            original_transaction_id=transaction_id,
            idempotency_key=idempotency_key,
        )

        # Audit log the reversal
        await audit.log_reversal(
            reversal_transaction_id=str(response.transaction_id),
            original_transaction_id=str(transaction_id),
            replayed=replayed,
            actor_id=current_user.user_id,
            ip_address=get_client_ip(request),
            request_id=get_request_id(request),
        )

        await db.commit()
        return response
    except Exception as e:
        await db.rollback()
        raise map_transfer_exception(e)


@router.get("/transfers/receipt", dependencies=[Depends(rate_limit)])
async def lookup_receipt(
    response: Response,
    key: str = Header(alias="Idempotency-Key"),
    actor: CurrentUser = Depends(read_transfers),
    db: AsyncSession = Depends(get_db),
) -> TransferResponse:
    """Look up an existing peer transfer for the authenticated actor without posting."""
    headers = {"Cache-Control": "no-store"}
    record = await IdempotencyRepository(db).get_existing(
        key=key, scope=f"transfer:{actor.user_id}"
    )
    if not record:
        raise HTTPException(
            404,
            "No receipt visible",
            headers={**headers, "X-SafeLedger-Error": "RECEIPT_NOT_FOUND"},
        )
    if not record.response_body:
        raise HTTPException(
            409,
            "Reconcile before retrying",
            headers={**headers, "X-SafeLedger-Error": "RECONCILIATION_REQUIRED"},
        )
    response.headers.update(headers)
    return TransferResponse.model_validate_json(record.response_body)
