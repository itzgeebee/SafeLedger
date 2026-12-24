from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.errors import map_transfer_exception
from app.api.v1.money import PaymentRoute
from app.db.db import get_db
from app.domain.exceptions import (
    InvalidTransferError,
    TransactionNotFoundError,
    UnauthorizedActionError,
)
from app.middleware.auth import CurrentUser
from app.middleware.integrations import read_transfers, write_transfers
from app.middleware.rate_limit import rate_limit
from app.schemas.hold import CaptureRequest, HoldRequest, HoldResponse
from app.services.holds import HoldService

router = APIRouter(
    route_class=PaymentRoute,
    prefix="/holds",
    tags=["Holds"],
    dependencies=[Depends(rate_limit)],
)


async def service(
    actor: CurrentUser = Depends(write_transfers), db: AsyncSession = Depends(get_db)
):
    return HoldService(db, actor)


Holds = Annotated[HoldService, Depends(service)]


@router.post("", status_code=201)
async def reserve(
    terms: HoldRequest,
    holds: Holds,
    key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128),
) -> HoldResponse:
    try:
        result = await holds.reserve(terms, key)
        await holds.session.commit()
        return result
    except Exception as exc:
        raise map_transfer_exception(exc)


async def lookup(response, db, actor, key, hold_id=None):
    response.headers["Cache-Control"] = "no-store"
    try:
        return await HoldService(db, actor).receipt(key, hold_id)
    except (UnauthorizedActionError, InvalidTransferError) as exc:
        raise map_transfer_exception(exc) from exc
    except TransactionNotFoundError as exc:
        raise HTTPException(
            404,
            "No receipt visible",
            headers={
                "Cache-Control": "no-store",
                "X-SafeLedger-Error": "RECEIPT_NOT_FOUND",
            },
        ) from exc


@router.get("/receipt")
async def reservation_receipt(
    response: Response,
    key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128),
    actor: CurrentUser = Depends(read_transfers),
    db: AsyncSession = Depends(get_db),
) -> HoldResponse:
    """Read the current hold by its original reservation key."""
    return await lookup(response, db, actor, key)


@router.get("/{hold_id}/capture/receipt")
async def capture_receipt(
    response: Response,
    hold_id: UUID,
    key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128),
    actor: CurrentUser = Depends(read_transfers),
    db: AsyncSession = Depends(get_db),
) -> HoldResponse:
    """Read the original capture response, even after subsequent captures."""
    return await lookup(response, db, actor, key, hold_id)


@router.get("/{hold_id}")
async def get_hold(
    hold_id: UUID,
    actor: CurrentUser = Depends(read_transfers),
    db: AsyncSession = Depends(get_db),
) -> HoldResponse:
    holds = HoldService(db, actor)
    try:
        return await holds.describe(await holds.get(hold_id))
    except Exception as exc:
        raise map_transfer_exception(exc)


async def finish(
    holds: HoldService,
    hold_id: UUID,
    capture: bool,
    request: CaptureRequest | None = None,
    key: str | None = None,
) -> HoldResponse:
    try:
        result = await holds.finish(hold_id, capture=capture, request=request, key=key)
        await holds.session.commit()
        return result
    except Exception as exc:
        raise map_transfer_exception(exc)


@router.post("/{hold_id}/capture")
async def capture_hold(
    hold_id: UUID,
    holds: Holds,
    request: CaptureRequest | None = None,
    key: str | None = Header(
        None, alias="Idempotency-Key", min_length=1, max_length=128
    ),
) -> HoldResponse:
    if request and (not key or not key.strip()):
        raise HTTPException(422, "Idempotency-Key required for amount-based capture")
    return await finish(holds, hold_id, True, request, key)


@router.post("/{hold_id}/release")
async def release_hold(hold_id: UUID, holds: Holds) -> HoldResponse:
    return await finish(holds, hold_id, False)
