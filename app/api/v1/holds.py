from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.errors import map_transfer_exception
from app.db.db import get_db
from app.middleware.auth import CurrentUser
from app.middleware.integrations import read_transfers, write_transfers
from app.middleware.rate_limit import rate_limit
from app.schemas.hold import CaptureRequest, HoldRequest, HoldResponse
from app.services.holds import HoldService

router = APIRouter(prefix="/holds", tags=["Holds"], dependencies=[Depends(rate_limit)])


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
