import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.db import get_db
from app.middleware.auth import CurrentUser, verify_jwt
from app.middleware.integrations import Scope, key_digest
from app.middleware.rate_limit import rate_limit
from app.models import APIKey, User
from app.services.audit_service import AuditService

router = APIRouter(
    prefix="/api-keys", tags=["API keys"], dependencies=[Depends(rate_limit)]
)


class IssueKey(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    label: str = Field(min_length=1, max_length=64)
    scopes: set[Scope] = Field(min_length=1)
    expires_in_days: int = Field(default=90, ge=1, le=365)


class KeyInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    label: str
    scopes: list[Scope]
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None


class IssuedKey(KeyInfo):
    secret: str


async def active_owner(
    actor: CurrentUser = Depends(verify_jwt), db: AsyncSession = Depends(get_db)
) -> UUID:
    try:
        user_id = UUID(actor.user_id)
    except ValueError:
        raise HTTPException(403, "Active account required")
    user = await db.get(User, user_id)
    if not user or not user.is_active:
        raise HTTPException(403, "Active account required")
    return user_id


@router.post("", status_code=201)
async def issue(
    payload: IssueKey,
    response: Response,
    actor: CurrentUser = Depends(verify_jwt),
    owner: UUID = Depends(active_owner),
    db: AsyncSession = Depends(get_db),
) -> IssuedKey:
    if not all(actor.has_scope(scope) for scope in payload.scopes):
        raise HTTPException(403, "Cannot delegate a missing permission")
    secret = "sl_" + secrets.token_urlsafe(32)
    key = APIKey(
        label=payload.label,
        owner_id=owner,
        digest=key_digest(db, secret),
        scopes=sorted(payload.scopes),
        expires_at=datetime.now(UTC) + timedelta(days=payload.expires_in_days),
    )
    db.add(key)
    await db.flush()
    await AuditService(db).log(
        action="api_key.issued",
        resource_type="api_key",
        resource_id=str(key.id),
        actor_id=str(owner),
        new_state={"scopes": key.scopes, "expires_at": key.expires_at.isoformat()},
    )
    result = IssuedKey(**KeyInfo.model_validate(key).model_dump(), secret=secret)
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("", response_model=list[KeyInfo])
async def list_keys(
    owner: UUID = Depends(active_owner), db: AsyncSession = Depends(get_db)
):
    return (
        await db.scalars(
            select(APIKey)
            .where(APIKey.owner_id == owner)
            .order_by(APIKey.created_at.desc())
        )
    ).all()


@router.delete("/{key_id}", status_code=204)
async def revoke(
    key_id: UUID,
    owner: UUID = Depends(active_owner),
    db: AsyncSession = Depends(get_db),
) -> Response:
    key = await db.scalar(
        select(APIKey).filter_by(id=key_id, owner_id=owner).with_for_update()
    )
    if not key:
        raise HTTPException(404, "Key not found")
    if key.revoked_at is None:
        key.revoked_at = datetime.now(UTC)
        await AuditService(db).log(
            action="api_key.revoked",
            resource_type="api_key",
            resource_id=str(key.id),
            actor_id=str(owner),
        )
        await db.commit()
    return Response(status_code=204)
