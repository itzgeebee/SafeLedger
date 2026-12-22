from hashlib import sha256
from typing import Annotated, Literal

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.db import get_db
from app.middleware.auth import CurrentUser, security, verify_jwt
from app.models import APIKey, User

Scope = Literal["accounts:read", "transfers:read", "transfers:write"]


def key_digest(db: AsyncSession, token: str) -> str:
    tenant = db.info.get("tenant", "default")
    return sha256(f"{tenant}:{token}".encode()).hexdigest()


def wallet_access(scope: Scope):
    """Only explicitly selected wallet routes accept machine credentials."""

    async def authenticate(
        credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)],
        db: AsyncSession = Depends(get_db),
    ) -> CurrentUser:
        token = credentials.credentials
        if not token.startswith("sl_"):
            return await verify_jwt(credentials, db)
        key = await db.scalar(
            select(APIKey)
            .join(User, User.id == APIKey.owner_id)
            .where(
                APIKey.digest == key_digest(db, token),
                APIKey.revoked_at.is_(None),
                APIKey.expires_at > func.now(),
                User.is_active.is_(True),
            )
        )
        if not key:
            raise HTTPException(401, "Invalid or expired API key")
        if scope not in key.scopes:
            raise HTTPException(403, "Missing API key scope")
        return CurrentUser(user_id=str(key.owner_id), scopes=key.scopes)

    return authenticate


read_accounts = wallet_access("accounts:read")
read_transfers = wallet_access("transfers:read")
write_transfers = wallet_access("transfers:write")
